"""作品目录里只写一份 UTF-8 文件。打开已有作品不执行写入。"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from filelock import Timeout

from core.common.api_providers import PROVIDER_LABELS
from core.common.locks import project_lock
from core.generation.novel import (
    DEFAULT_PROSE_STYLE,
    MATERIALS,
    PARAMETERS,
    SOURCE_LABELS,
    STAGES,
    Conversation,
    DiscussionAccess,
    DiscussionRound,
    DiscussionSource,
    DiscussionTrace,
    DiscussionTurn,
    Message,
    Novel,
    RequestRecord,
    ToolExchange,
    Usage,
)

FILENAME = "novelwriter.json"
LOCKNAME = ".novelwriter.lock"
FORMAT = "NovelWriter/1"


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("文本字段格式不正确")
    return value


def _number(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("用量字段格式不正确")
    return value


def _positive(value: object) -> int:
    number = _number(value)
    if not number:
        raise ValueError("章节与行号须为正整数")
    return number


def _boolean(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("开关字段格式不正确")
    return value


def _list(value: object) -> list:
    if not isinstance(value, list):
        raise ValueError("列表字段格式不正确")
    return value


def _stage(value: object) -> str:
    stage = _text(value)
    if stage not in STAGES:
        raise ValueError("无法识别讨论阶段")
    return stage


def _messages(values: list, *, chat: bool = False) -> list[Message]:
    if not isinstance(values, list):
        raise ValueError("消息列表格式不正确")
    result = [Message(**m) for m in values]
    if chat and any(m.role == "system" for m in result):
        raise ValueError("讨论记录中不能包含系统消息")
    return result


def _usage(data: dict, estimate: object) -> Usage:
    usage = Usage(**data)
    for value in (usage.prompt, usage.completion, usage.total, estimate):
        if value is not None:
            _number(value)
    return usage


def _request(data: dict) -> RequestRecord:
    estimate = data.get("estimated_total")
    usage = _usage(data["usage"], estimate)
    return RequestRecord(
        tuple(_messages(data["messages"])), _text(data["provider"]), _text(data["model"]),
        _text(data["returned_model"]), usage, _text(data["finish_reason"]), estimate,
    )


def _source(data: dict) -> DiscussionSource:
    source = DiscussionSource(**data)
    if _text(source.stage) not in SOURCE_LABELS:
        raise ValueError("无法识别讨论来源")
    _boolean(source.unsaved)
    if source.chapter is not None:
        if source.stage not in ("chapters", "scenes"):
            raise ValueError("该材料没有章号")
        _positive(source.chapter)
    elif source.stage == "chapters":
        raise ValueError("正文来源缺少章号")
    if source.first_line is not None:
        if _positive(source.first_line) > _positive(source.last_line):
            raise ValueError("来源行号范围无效")
    elif source.last_line is not None:
        raise ValueError("来源缺少起始行号")
    return source


def _quote_source(data: dict) -> DiscussionSource | None:
    value = data.get("quote_source")
    return _source(value) if value is not None else None


def _conversation(data: dict) -> Conversation:
    messages = _messages(data["messages"], chat=True)
    turns = []
    last_index = -1
    for turn in _list(data.get("turns", [])):
        index = _number(turn["message_index"])
        if (index <= last_index or index + 1 >= len(messages)
                or messages[index].role != "user" or messages[index + 1].role != "assistant"):
            raise ValueError("讨论轮次与消息位置不符")
        last_index = index
        stage, chapter = _stage(turn["stage"]), turn["chapter"]
        if stage == "chapters":
            _positive(chapter)
        elif chapter is not None:
            raise ValueError("讨论对象的章号无效")
        sources = tuple(_source(source) for source in _list(turn["sources"]))
        turns.append(DiscussionTurn(index, stage, chapter, _text(turn["quote"]), sources, _quote_source(turn)))
    return Conversation(_text(data["title"]), messages, _text(data["draft"]), _text(data["quote"]),
                        turns, _quote_source(data))


def _tool_call(data: dict) -> ToolExchange:
    result = _text(data["result"])
    if not result or not isinstance(json.loads(result), dict):
        raise ValueError("完整讨论中的工具返回格式不正确")
    return ToolExchange(_text(data["call_id"]), _text(data["name"]), _text(data["arguments"]),
                        result, _boolean(data["executed"]))


def _discussion(data: dict) -> DiscussionTrace:
    rounds = []
    for reply in _list(data["rounds"]):
        estimate = reply["estimated_total"]
        calls = tuple(_tool_call(call) for call in _list(reply["calls"]))
        rounds.append(DiscussionRound(_text(reply["returned_model"]), _text(reply["finish_reason"]),
                                      _usage(reply["usage"], estimate), estimate, _text(reply["text"]), calls))
    attempted = _positive(data["attempted"])
    if attempted != len(rounds) or not rounds[-1].text.strip() or rounds[-1].calls:
        raise ValueError("最近一次完整讨论缺少最终回复")
    tools, options = _text(data["tools"]), _text(data["options"])
    _list(json.loads(tools))
    if not isinstance(json.loads(options), dict):
        raise ValueError("讨论请求参数格式不正确")
    access = None
    if data.get("access") is not None:
        access = DiscussionAccess(**data["access"])
        enabled = bool(_list(json.loads(_text(access.tools))))
        if (json.loads(tools) or rounds[0].calls or not rounds[0].text.strip()
                or access.decision not in ("allowed", "declined")
                or enabled != (access.decision == "allowed")
                or enabled != bool(_text(access.system).strip())
                or enabled != (attempted > 1)):
            raise ValueError("讨论查阅授权与内部状态不符")
    return DiscussionTrace(tuple(_messages(data["messages"])), _text(data["provider"]), _text(data["model"]),
                           tools, options, tuple(rounds), attempted, access)


def _load_book(raw: bytes) -> Novel:
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if data.pop("format") != FORMAT:
            raise ValueError("不支持的作品文件版本")
        data.setdefault("last_discussion", None)
        _text(data.setdefault("prose_style", DEFAULT_PROSE_STYLE))
        _boolean(data.setdefault("prose_style_enabled", True))
        if data.keys() != {f.name for f in fields(Novel)}:
            raise ValueError("作品字段与当前版本不符")
        if data["provider"] not in PROVIDER_LABELS:
            raise ValueError("无法识别作品的模型服务")
        for items, names in ((data["parameters"], PARAMETERS), (data["texts"], MATERIALS)):
            if set(items.keys()) != set(names):
                raise ValueError("作品参数或阶段字段不完整")
            for value in items.values():
                _text(value)
        chapters = {}
        for key, value in data["chapters"].items():
            if not key.isdecimal() or int(key) < 1 or str(int(key)) != key:
                raise ValueError("章号必须是正整数")
            chapters[int(key)] = _text(value)
        data["chapters"] = chapters
        if not isinstance(data["conversations"], list):
            raise ValueError("会话列表格式不正确")
        data["conversations"] = [_conversation(s) for s in data["conversations"]] or [Conversation()]
        data["requests"] = {key: _request(record) for key, record in data["requests"].items()}
        if data["last_discussion"] is not None:
            data["last_discussion"] = _discussion(data["last_discussion"])
        recent = _text(data["last_request"])
        if recent == "discussion" and data["last_discussion"] is None:
            raise ValueError("缺少最近一次讨论记录")
        if recent not in ("", "discussion") and recent not in data["requests"]:
            raise ValueError("缺少本次讨论状态")
        _number(data["total_tokens"])
        _number(data["missing_usage"])
        return Novel(**data)
    except (KeyError, TypeError, AttributeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{FILENAME} 无法打开，请检查格式或版本（{exc}）") from exc


def _fingerprint(raw: bytes) -> bytes:
    return hashlib.sha256(raw).digest()


def _empty_lock(path: Path) -> bool:
    return (path.name == LOCKNAME and not path.is_symlink() and path.is_file()
            and path.stat().st_size == 0)


def _replace(path: Path, raw: bytes) -> None:
    handle = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".novel-", suffix=".tmp",
                                         delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass
class ProjectFile:
    root: Path
    fingerprint: bytes | None = None
    legacy: bool = False

    @classmethod
    def new(cls, directory: str | Path) -> ProjectFile:
        root = Path(directory).resolve()
        root.mkdir(parents=True, exist_ok=True)
        if any(not _empty_lock(p) for p in root.iterdir()):
            raise ValueError("新作品需要空目录。要继续已有作品，请使用「打开」。")
        return cls(root)

    @classmethod
    def open(cls, directory: str | Path) -> tuple[ProjectFile, Novel]:
        root = Path(directory).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("请选择作品文件夹")
        path = root / FILENAME
        if path.is_symlink():
            raise ValueError("作品文件不能是符号链接")
        if path.exists():
            raw = path.read_bytes()
            return cls(root, _fingerprint(raw)), _load_book(raw)
        from core.generation.legacy import read_legacy
        return cls(root, legacy=True), read_legacy(root)

    def save(self, book: Novel) -> None:
        path = self.root / FILENAME
        data = asdict(book)
        # 默认目标沿用旧作品的字段集合。显式清空需要保留，重开时不能再次填入默认值。
        if data["prose_style"] == DEFAULT_PROSE_STYLE:
            del data["prose_style"]
        if data["prose_style_enabled"]:
            del data["prose_style_enabled"]
        raw = json.dumps({"format": FORMAT, **data}, ensure_ascii=False, indent=2).encode()
        lock = self.root / LOCKNAME
        if path.is_symlink() or lock.is_symlink():
            raise ValueError("作品文件或锁文件不能是符号链接")
        if lock.exists() and not _empty_lock(lock):
            raise ValueError("作品锁文件异常，未覆盖原文件")
        try:
            with project_lock(str(lock), timeout=0):
                current = _fingerprint(path.read_bytes()) if path.exists() else None
                if current != self.fingerprint:
                    raise ValueError("作品已被外部修改或移除，未覆盖。请保留当前编辑后重新打开。")
                if current is None and not self.legacy and any(p != lock for p in self.root.iterdir()):
                    raise ValueError("作品目录已有其他文件，请检查保存位置")
                _replace(path, raw)
                self.fingerprint = _fingerprint(raw)
                self.legacy = False
        except Timeout as exc:
            raise ValueError("作品正在被其他窗口保存，请稍后再保存") from exc
