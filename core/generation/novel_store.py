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
    MATERIALS,
    PARAMETERS,
    Conversation,
    Message,
    Novel,
    RequestRecord,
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


def _messages(values: list, *, chat: bool = False) -> list[Message]:
    if not isinstance(values, list):
        raise ValueError("消息列表格式不正确")
    result = [Message(**m) for m in values]
    if chat and any(m.role == "system" for m in result):
        raise ValueError("讨论记录中不能包含系统消息")
    return result


def _request(data: dict) -> RequestRecord:
    usage = Usage(**data["usage"])
    estimate = data.get("estimated_total")
    for value in (usage.prompt, usage.completion, usage.total, estimate):
        if value is not None:
            _number(value)
    return RequestRecord(
        tuple(_messages(data["messages"])), _text(data["provider"]), _text(data["model"]),
        _text(data["returned_model"]), usage, _text(data["finish_reason"]), estimate,
    )


def _load_book(raw: bytes) -> Novel:
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if data.pop("format") != FORMAT:
            raise ValueError("不支持的作品文件版本")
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
        data["conversations"] = [
            Conversation(_text(s["title"]), _messages(s["messages"], chat=True),
                         _text(s["draft"]), _text(s["quote"]))
            for s in data["conversations"]
        ] or [Conversation()]
        data["requests"] = {key: _request(record) for key, record in data["requests"].items()}
        if _text(data["last_request"]) and data["last_request"] not in data["requests"]:
            raise ValueError("缺少本次请求记录")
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
        raw = json.dumps({"format": FORMAT, **asdict(book)}, ensure_ascii=False, indent=2).encode()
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
