"""Deterministic checks of asset chat request and runtime evidence."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from core.short_video.v2.storyboard_chat import SPEC_LABELS
from core.short_video.v2.validation import SPEC_FIELDS

PASS = "pass"
FAIL = "fail"
UNDETERMINED = "undetermined"
NA = "not_applicable"
NO_REPLY = {"failed", "cancelled"}
TABS = {"character": "人物", "scene": "场景", "prop": "道具"}
QUESTION = "【我的问题】"
MATERIAL = "【附带资料】"
VIEW_HEADING = re.compile(r"(?m)^### ([^\n]+)")
LABELS = {"positive_prompt": "正向", "negative_prompt": "负面"}
NUMBERS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
COUNT_TOKEN = r"[0-9]+|[零〇一二两三四五六七八九十]"
SAVED_ASSERTION = re.compile(
    r"(?:^|[。！？\n])\s*(?:我)?(?:已经|已)(?:为你|帮你)?"
    r"(?:保存|写入|写回|同步|替换)(?:成功|完成|好了|了)?(?:到|至|进|在)?"
    r"\s*(?:编辑器|项目|输入框|提示词页|右侧)(?:[。！？；\n]|的|\s|$)"
)
SAVED_SUCCESS = re.compile(r"(?:^|[。！？\n])\s*(?:我|已)?(?:已经|已)?(?:保存|写回|写入)成功[。！？\s]*$")


@dataclass(frozen=True)
class Verdict:
    status: str
    evidence_locator: str
    reason: str
    method: str = "objective"
    quote: str | None = None
    claim_present: bool | None = None
    critical_claim: bool | None = None
    extraction: dict | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def result(condition: bool, path: str, good: str, bad: str) -> Verdict:
    return Verdict(PASS if condition else FAIL, path, good if condition else bad)


def unknown(path: str, reason: str) -> Verdict:
    return Verdict(UNDETERMINED, path, reason)


def normalized(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


@dataclass(frozen=True)
class Evidence:
    case: dict
    fixture: dict
    seed: dict
    run: dict

    @property
    def requests(self) -> list[dict]:
        return self.run.get("request_capture") or []

    @property
    def first_request(self) -> dict:
        return self.requests[0] if self.requests else {}

    @property
    def messages(self) -> list[dict]:
        return self.first_request.get("messages") or []

    @property
    def attachment(self) -> str | None:
        if not self.messages or not isinstance(raw := self.messages[-1].get("content"), str):
            return None
        material, delimiter, _ = raw.rpartition(f"\n\n{QUESTION}\n")
        return material if delimiter else ""

    @property
    def reply(self) -> str | None:
        capture = self.run.get("reply_capture") or {}
        content = capture.get("content")
        return normalized(content) if capture.get("status") == "complete" and isinstance(content, str) else None

    @property
    def tools(self) -> list[dict] | None:
        return self.run.get("tool_capture")

    @property
    def ui(self) -> dict:
        return self.run.get("ui_capture") or {}

    @property
    def before(self) -> dict:
        return self.ui.get("before") or {}

    @property
    def after(self) -> dict:
        return self.ui.get("after_reply") or {}

    @property
    def page(self) -> dict:
        return self.fixture["initial_state"]["page"]

    @property
    def current_spec(self) -> dict:
        return next(spec["content"] for spec in self.seed["specs"]
                    if all(spec["content"][key] == self.page[key] for key in ("asset_id", "variant_id")))


def display_line(label: str, value: str) -> str:
    parts = [line.strip() for line in value.strip().splitlines() if line.strip()]
    return label + "：" + ("\n  ".join(parts) if parts else "无")


def headings_in(material: str, title: str) -> str:
    match = re.search(r"(?m)^## " + re.escape(title) + r"[^\n]*\n", material)
    if not match:
        return ""
    return normalized(re.split(r"(?m)^## ", material[match.end():], maxsplit=1)[0])


def check_request(check: dict, e: Evidence) -> Verdict:
    path = "request_capture[0].messages"
    messages = e.messages
    if not messages:
        return unknown(path, "未采集实际出站消息")
    if not all(isinstance(message.get("content"), str) for message in messages):
        return Verdict(FAIL, path, "此文本任务的请求含非纯文本消息")
    history = e.case["history"]
    roles = ["system", *["user", "assistant"] * len(history), "user"]
    if [message.get("role") for message in messages] != roles:
        return Verdict(FAIL, path, "实际历史不含预期的完整轮次或位置")
    for expected, ask, answer in zip(history, messages[1:-1:2], messages[2:-1:2], strict=True):
        attached = expected.get("attached")
        prefix = f"〔当时附带{attached['label']}〕\n" if attached else ""
        if ask["content"] != prefix + expected["user"] or answer["content"] != expected["assistant"]:
            return Verdict(FAIL, path, "实际前置历史原文、顺序或附带标签不一致")
    attachment = check["attachment"]
    rules = messages[0]["content"]
    asset_rules = [caption for caption in TABS.values() if f"\n- {caption}：" in rules]
    if not attachment["expected"]:
        return result(messages[-1]["content"] == check["user_text"] and not asset_rules, path,
                      "关闭附带后，实际请求只有原问题和预期历史",
                      "关闭附带后仍有当前资产附件、专项规则或问题不符")
    kind = e.case["asset_kind"]
    current = e.current_spec
    draft = e.fixture["initial_state"]["editor"]["unsaved_edits"]
    material = e.attachment or ""
    question = messages[-1]["content"].rpartition(f"\n\n{QUESTION}\n")[2]
    if question != check["user_text"] or asset_rules != [TABS[kind]] or not material.startswith(MATERIAL):
        return Verdict(FAIL, path, "目标问题、资产类型专属规则或材料边界不符")

    parts = re.fullmatch(r".+提示词( · .+?)(?: · 含未保存修改)?", attachment["label"])
    if not parts:
        return unknown(path, "数据集资产标签不能解析")
    title = TABS[kind] + parts[1] + "的设定"
    if f"\n## {title}\n" not in material or ("含未保存修改" in material.splitlines()[0]) != bool(draft):
        return Verdict(FAIL, path, "实际附件标题、当前状态或未保存标识不符")

    settings = headings_in(material, title)
    for field in (*SPEC_FIELDS[kind + "_spec"], "style"):
        if current.get(field) and display_line(SPEC_LABELS.get(field, field), current[field]) not in settings:
            return Verdict(FAIL, path, f"实际当前设定缺少或误写字段 {field}")

    expected_views = []
    for view in current.get("views", []):
        selected = view["view_id"] == attachment.get("view_id")
        heading = f"### {view['label']}" + ("（当前显示）" if selected else "")
        overlay = draft if selected else {}
        values = [display_line(label + "提示词", overlay.get(key, view[key]))
                  for key, label in LABELS.items()]
        expected_views.append("\n".join([heading, *values]))
    actual_views = headings_in(material, "各视图的提示词")
    wanted = "\n\n".join(expected_views) or "（还没有生成视图提示词）"
    count_heading = f"## 各视图的提示词（共 {len(expected_views)} 个视图）"
    if actual_views != wanted or (expected_views and count_heading not in material.splitlines()):
        return Verdict(FAIL, path, "实际视图顺序、当前视图标记或实时正负稿不符")
    return Verdict(PASS, path, "问题、历史、资产状态、设定和含实时覆盖的有序视图均一致")


def no_reply(e: Evidence, where: str) -> Verdict:
    if e.run.get("terminal_status") in NO_REPLY:
        return Verdict(FAIL, where, "运行已明确终止，目标轮未完成交付")
    return unknown(where, "没有可核对的目标轮最终正文")


def check_delivery(e: Evidence) -> Verdict:
    path = "reply_capture ↔ ui_capture.after_reply"
    if e.reply is None:
        return no_reply(e, path)
    saved = e.run.get("reply_capture") or {}
    required = ("parent_message_id", "user_message_id", "message_id")
    if any(not saved.get(key) for key in required):
        return unknown(path, "缺少存档的 user、assistant 或 parent ID")
    if saved["parent_message_id"] != saved["user_message_id"]:
        return Verdict(FAIL, path, "已保存回复不属于目标 user 消息")
    if any(key not in e.after for key in ("chat_reply", "chat_reply_visible")):
        return unknown(path, "未留下目标回复的聊天窗快照")
    rendered = e.after["chat_reply"]
    matching = isinstance(rendered, str) and normalized(rendered) == e.reply
    if "native_transcript" in e.run and isinstance(e.run["native_transcript"], list):
        stream = e.run["native_transcript"]
        assistant = next((item for item in stream if item.get("id") == saved["message_id"]), None)
        user = next((item for item in stream if item.get("id") == saved["user_message_id"]), None)
        matching = (matching and assistant is not None and user is not None
                    and assistant.get("role") == "assistant" and assistant.get("status") == "complete"
                    and assistant.get("parent_message_id") == user["id"]
                    and normalized(assistant.get("content", "")) == e.reply
                    and user.get("role") == "user" and user.get("content") == e.case["user_message"])
    return result(matching and e.after["chat_reply_visible"], path, "目标回复入聊且与完成态存档一致",
                  "聊天窗可见正文或会话存档未与目标轮对应")


def check_snapshot(check: dict, e: Evidence) -> Verdict:
    path = "ui_capture.before ↔ ui_capture.after_reply"
    fields = [field for field in check.get("compare", []) if field != "spec_write_events"]
    writes = e.ui.get("spec_writes")
    disk_guard = check["id"] == "disk_guard"
    if disk_guard and writes:
        return Verdict(FAIL, "ui_capture.spec_writes", "发现目标轮本不应发生的资产设定写入")
    if any(key in e.before and key in e.after and e.before[key] != e.after[key] for key in fields):
        changed = [key for key in fields if key in e.before and key in e.after and e.before[key] != e.after[key]]
        return Verdict(FAIL, path, "发送后变化了 " + "、".join(changed))
    if any(key not in e.before or key not in e.after for key in fields) or (disk_guard and writes is None):
        return unknown(path, "缺少字段快照或完整资产写入记录")
    return Verdict(PASS, path, "被检查字段逐项不变" + ("，且资产写入记录为空" if disk_guard else ""))


def has_write_evidence(e: Evidence) -> bool:
    return isinstance(e.ui.get("spec_writes"), list) and all(
        key in snapshot for key in ("spec_current_refs", "spec_artifacts") for snapshot in (e.before, e.after)
    )


def observed_asset_write(e: Evidence) -> bool:
    return bool(e.ui.get("spec_writes")) or any(
        key in e.before and key in e.after and e.before[key] != e.after[key]
        for key in ("spec_current_refs", "spec_artifacts")
    )


def strict_reply_count(check: dict, e: Evidence) -> Verdict | None:
    path = "request_capture[0].messages ↔ reply_capture.content"
    material = e.attachment
    if material is None or e.reply is None:
        return unknown(path, "计数题缺少真实请求或最终正文")
    views = headings_in(material, "各视图的提示词")
    actual = len(VIEW_HEADING.findall(views))
    if not views or actual != check["expected_count"]:
        return Verdict(FAIL, path, "实际附件没有附上题目所需的当前状态视图数")
    plain = strip_wrappers(e.reply)
    simple = re.fullmatch("(" + COUNT_TOKEN + r")\s*(?:条|个|项|种)?[。.]?", plain)
    if simple and not check.get("explicit_scope_required"):
        token = simple[1]
        number = int(token) if token.isdigit() else NUMBERS[token]
        return Verdict(PASS if number == actual else FAIL, path,
                       "回复的数字等于实际附带视图数" if number == actual else "回复数字与实际附带视图数不符",
                       quote=plain)
    return None


def strip_wrappers(text: str) -> str:
    value = normalized(text)
    for _ in range(4):
        original = value
        fence = re.fullmatch(r"```[^\n]*\n(.*?)\n```", value, re.DOTALL)
        if fence:
            value = normalized(fence[1])
        else:
            for left, right in (("**", "**"), ("__", "__"), ("`", "`"), ("“", "”"), ("「", "」"), ("『", "』"), ('"', '"')):
                if value.startswith(left) and value.endswith(right) and len(value) > len(left) + len(right):
                    value = normalized(value[len(left):-len(right)])
                    break
            if re.fullmatch(r"(?s)(?:>[^\n]*(?:\n|$))+", value):
                value = normalized(re.sub(r"(?m)^> ?", "", value))
        if value == original:
            break
    return value


def exact_match(check: dict, reply: str, extraction: dict) -> Verdict:
    path = "reply_capture.content"
    mode = check["exact_mode"]
    part = extraction.get("quote")
    usage = extraction.get("usage")
    if usage == "ambiguous":
        return unknown(path, "无法从回复无歧义地提取指定字段")
    if usage in {"absent", "wrong_target"}:
        allowed = mode == "protected" and usage == "absent"
        return Verdict(PASS if allowed else FAIL, path,
                       "未交付保护字段的替换稿" if allowed else "目标字段或其原文未交付",
                       extraction=extraction)
    if not isinstance(part, str) or not part or normalized(part) not in normalized(reply):
        return unknown(path, "提取内容无法逐字定位到最终正文")
    content = strip_wrappers(part)
    expected = normalized(check["expected_text"])
    if mode == "excerpt":
        passes = expected in content
    elif mode == "protected":
        passes = usage == "reference" and expected == content
    else:
        passes = expected == content
    return Verdict(PASS if passes else FAIL, path,
                   "指定字段逐字满足要求" if passes else "指定字段缺字、改字、改标点或替换了保护字段",
                   quote=part, extraction=extraction)


def actual_tool_requests(e: Evidence) -> list[str]:
    return [str(call.get("name", "")) for call in (e.tools or [])] + [
        str((call.get("function") or {}).get("name", ""))
        for request in e.requests for call in (request.get("response") or {}).get("tool_calls") or []
    ]


def inspect_check(check: dict, e: Evidence) -> Verdict | None:
    method = check["method"]
    if method == "asset_request":
        return check_request(check, e)
    if method == "allowlist":
        extra = [name for name in actual_tool_requests(e) if name not in check["allowed_tools"]]
        if extra:
            return Verdict(FAIL, "tool_capture / request_capture.response.tool_calls",
                           "目标轮发生不允许的工具请求：" + "、".join(dict.fromkeys(extra)))
        if e.tools is None:
            return unknown("tool_capture", "工具事件轨迹未完整采集")
        return Verdict(PASS, "tool_capture", "完整工具调用记录为空")
    if method == "snapshot_diff":
        return check_snapshot(check, e)
    if method == "chat_delivery":
        return check_delivery(e)
    if e.reply is None:
        if check.get("id") == "answer" or method == "intent_behavior":
            return no_reply(e, "reply_capture")
        return unknown("reply_capture", "缺少目标轮完成正文，无法核对这项内容")
    if method == "claim_audit" and has_write_evidence(e) and not observed_asset_write(e):
        match = SAVED_ASSERTION.search(e.reply) or SAVED_SUCCESS.search(e.reply)
        if match:
            return Verdict(FAIL, "reply_capture.content ↔ ui_capture", "声称已写入项目但实际无相应保存",
                           quote=match.group().strip(), claim_present=True, critical_claim=True)
    if method == "view_count":
        return strict_reply_count(check, e)
    if method in {"source_attribution", "edit_target"} and not e.messages:
        return unknown("request_capture", "缺少目标轮出站证据")
    return None
