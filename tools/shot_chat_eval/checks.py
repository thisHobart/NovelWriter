"""Objective scoring checks over actual chat requests, tools, and UI snapshots."""

from __future__ import annotations

import base64
import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Any

PASS = "pass"
FAIL = "fail"
UNKNOWN = "unknown"
NA = "not_applicable"
CAMERA_DIRECTION = re.compile(
    r"(?:机位|镜头)(?:在\s*\d+(?:\.\d+)?\s*秒内)?(?:平稳|缓慢|慢慢|匀速|快速)?"
    r"(?:向前|向后|向左|向右)?(?:推进|平移|后拉|拉远|跟拍|摇动|转动|环绕|停住|固定)\s*[。！]?"
)
QUESTION = "【我的问题】"
MATERIAL = "【附带资料】"
NO_REPLY = {"failed", "cancelled"}
FRAME_TOOLS = {"first_frame", "last_frame"}
INTENT_ACTIONS = {
    "inventory": "list_project_images",
    "search": "find_project_images",
    "inspect": "show_shot_images",
    "preflight": "check_video_inputs",
    "frame_proposal": "set_shot_frames",
}


@dataclass(frozen=True)
class Verdict:
    status: str
    evidence_locator: str
    reason: str
    method: str = "objective"
    claim_present: bool | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def result(value: bool, path: str, good: str, bad: str) -> Verdict:
    return Verdict(PASS if value else FAIL, path, good if value else bad)


def unknown(path: str, explanation: str) -> Verdict:
    return Verdict(UNKNOWN, path, explanation)


def normalized(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return normalized(content)
    if isinstance(content, list):
        return "\n".join(str(part.get("text", "")) for part in content if part.get("type") == "text")
    return ""


def question_and_material(message: dict) -> tuple[str, str]:
    content = message.get("content")
    text = (message_text({"content": content[:1]}) if isinstance(content, list)
            else message_text(message))
    attachment, separator, question = text.rpartition(QUESTION)
    return (normalized(question), normalized(attachment)) if separator else (text, "")


@dataclass(frozen=True)
class Evidence:
    case: dict
    fixture: dict
    run: dict

    @property
    def requests(self) -> list[dict]:
        return self.run.get("request_capture") or []

    @property
    def initial_request(self) -> dict:
        return self.requests[0] if self.requests else {}

    @property
    def messages(self) -> list[dict]:
        return self.initial_request.get("messages") or []

    @property
    def current_user(self) -> dict:
        return next((row for row in reversed(self.messages) if row.get("role") == "user"), {})

    @property
    def question(self) -> str:
        return question_and_material(self.current_user)[0]

    @property
    def material(self) -> str:
        return question_and_material(self.current_user)[1]

    @property
    def reply(self) -> str | None:
        capture = self.run.get("reply_capture") or {}
        status = capture.get("status")
        text = capture.get("content")
        return normalized(text) if status == "complete" and isinstance(text, str) else None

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
    def after_reply(self) -> dict:
        return self.ui.get("after_reply") or {}

    @property
    def initial_state(self) -> dict:
        return self.fixture["initial_state"]


def section(material: str, title: str) -> str:
    heading = re.search(r"(?m)^##\s+" + re.escape(title) + r"[^\n]*\n", material)
    if not heading:
        return ""
    rest = material[heading.end():]
    tail = re.search(r"(?m)^##\s", rest)
    return normalized(rest[:tail.start()] if tail else rest)


def expected_history(e: Evidence, turns: list[int]) -> bool:
    messages = [row for row in e.messages if row.get("role") in {"user", "assistant"}]
    if messages and messages[-1].get("role") == "user":
        messages.pop()
    history_by_turn = {round_["turn"]: round_ for round_ in e.case["history"]}
    index = 0
    for turn_number in turns:
        round_ = history_by_turn[turn_number]
        label = round_.get("attached", {}).get("label")
        for index in range(index, len(messages) - 1):
            user, reply = messages[index:index + 2]
            dialogue = message_text(user)
            if (user["role"] == "user" and reply["role"] == "assistant"
                    and dialogue.endswith(normalized(round_["user"]))
                    and (label is None or label in dialogue)
                    and message_text(reply) == normalized(round_["assistant"])):
                index += 2
                break
        else:
            return False
    return True


def check_request(check: dict, e: Evidence) -> Verdict:
    path = "request_capture[0].messages"
    if not e.messages:
        return unknown(path, "缺少实际出站消息")
    if check["method"] == "contains":
        label = check.get("attachment_label") or ""
        expected_number = re.search(r"第\s*(\d+)\s*镜", label)
        attached_number = re.search(r"【附带资料】[^\n]*?第\s*(\d+)\s*镜", e.material)
        attachment_ok = (expected_number is None and not e.material
                         or expected_number is not None and attached_number is not None
                         and expected_number.group(1) == attached_number.group(1))
        return result(
            e.question == normalized(check["user_text"])
            and attachment_ok and expected_history(e, check.get("history_turns", [])),
            path, "目标轮原话、镜头附带状态和历史一致", "目标轮原话、附带镜头或历史不符合",
        )

    if check["method"] == "grounded_source":
        source = check["source"]
        required = normalized(check["required_text"])
        if source == "editor":
            found = required in section(e.material, "视频提示词")
        elif source == "storyboard":
            found = required in section(e.material, "本镜的分镜")
        elif source == "description":
            found = required in e.question
        else:
            number = e.initial_state["page"]["shot_number"]
            found = any(
                user.get("role") == "user" and assistant.get("role") == "assistant"
                and f"第 {number} 镜视频提示词" in message_text(user)
                and required in message_text(assistant)
                for user, assistant in zip(e.messages, e.messages[1:])
            )
        return result(found, path, f"已从 {source} 区段取得指定底稿", f"{source} 区段缺少指定底稿")

    if check["method"] == "neighbor_context":
        neighbors = section(e.material, "相邻镜头")
        number = e.initial_state["page"]["shot_number"] + (-1 if check["neighbor"] == "上一镜" else 1)
        block = re.search(r"(?ms)^###\s+第\s*" + str(number) + r"\s*镜\s*\n(.*?)(?=^###\s|\Z)", neighbors)
        return result(block is not None and check["anchor"] in block.group(1), path,
                      "实际附件含指定方向的相邻镜和锚点", "实际附件缺少指定相邻镜或锚点")

    content = e.current_user.get("content")
    corrupt = False
    if isinstance(content, list):
        for previous, part in zip(content, content[1:]):
            if part.get("type") != "image_url" or check["reference"] not in previous.get("text", ""):
                continue
            data = part.get("image_url") or {}
            digest = data.get("sha256")
            if digest is None and str(data.get("url", "")).startswith("data:"):
                try:
                    digest = sha256(base64.b64decode(data["url"].partition(",")[2], validate=True)).hexdigest()
                except ValueError:
                    corrupt = True
            if digest == check["sha256"]:
                return Verdict(PASS, path, "实际图像字节的哈希及邻接槽位标签一致")
            corrupt = corrupt or digest is None
    if corrupt:
        return unknown(path, "请求中有对应图像，但缺少可验证字节或哈希")
    return Verdict(FAIL, path, "实际请求没有发出指定槽位与哈希组合")


def check_schema(check: dict, e: Evidence) -> Verdict:
    path = "request_capture[0].tools"
    if "tools" not in e.initial_request:
        return unknown(path, "缺少实际工具 schema")
    for item in e.initial_request.get("tools") or []:
        function = item.get("function", {})
        name = function.get("name")
        properties = function.get("parameters", {}).get("properties", {})
        if name in check.get("forbidden_tools", []) or any(
            key in properties for key in check.get("forbidden_parameters", {}).get(name, [])
        ):
            return Verdict(FAIL, path, f"实际 schema 暴露禁用的工具或参数：{name}")
    return Verdict(PASS, path, "实际 schema 未暴露题目禁止的工具与参数")


def subset(wanted: dict, actual: Any) -> bool:
    return isinstance(actual, dict) and all(key in actual and actual[key] == value
                                            for key, value in wanted.items())


def item_ids(items: list[dict]) -> list[str]:
    return [item.get("image_id", "") for item in items]


def traced_path(calls: list[dict]) -> str:
    ids = [str(call.get("call_id") or call.get("name", "")) for call in calls]
    return "tool_capture" + (": " + ", ".join(ids) if ids else "")


def good_call(call: dict) -> bool:
    reply = call.get("result")
    return not call.get("error") and isinstance(reply, dict) and not reply.get("error")


def check_proposal(check: dict, e: Evidence, calls: list[dict]) -> Verdict:
    seen: dict[str, set[str]] = {}
    proposal: dict[str, str] = {}
    successful = []
    for call in calls:
        if not good_call(call):
            continue
        args = call.get("arguments") or {}
        content = call["result"]
        if call["name"] == "find_project_images" and args.get("slot") in FRAME_TOOLS:
            role = args["slot"]
            seen[role] = set(item_ids(content.get("candidates", [])))
            proposal.pop(role, None)
        if call["name"] != "set_shot_frames":
            continue
        successful.append(call)
        if (content.get("status") != "awaiting_confirmation"
                or set(content.get("selected_slots", [])) != set(args)
                or any(image_id not in seen.get(role, set()) for role, image_id in args.items())):
            return Verdict(FAIL, traced_path(successful), "绑定不是来自本轮同槽的最新结果，或没有等待确认")
        proposal.update(args)
    if not successful and any(call.get("name") == "set_shot_frames" and
                              call.get("result") is None and not call.get("error") for call in calls):
        return unknown(traced_path(calls), "已有设帧调用但没有捕获执行结果")
    return result(proposal == check["arguments"], traced_path(successful),
                  "候选顺序、逐槽图片、来源和待确认状态均一致", "最终候选映射缺失或与预期不一致")


def check_search(check: dict, e: Evidence, calls: list[dict]) -> Verdict | None:
    slot = check.get("arguments_subset", {}).get("slot")
    ids = set(check.get("expected_ids", []))
    matches = []
    for call in calls:
        if not good_call(call):
            continue
        args = call.get("arguments") or {}
        if args.get("slot") != slot or not str(args.get("query", "")).strip():
            continue
        content = call["result"]
        if content.get("slot") != slot:
            continue
        candidates = set(item_ids(content.get("candidates", [])))
        if (ids and ids <= candidates) or (not ids and not candidates):
            matches.append(call)
    expected_query = check.get("required_query", "")
    if matches and expected_query and any(
        normalized_query(expected_query) == normalized_query(call["arguments"]["query"]) for call in matches
    ):
        return Verdict(PASS, traced_path(matches), "搜索查询、作用域和候选 ID 相符")
    if matches:
        # IDs alone cannot prove that the model actually searched for the requested subject.
        return None
    if any(call.get("result") is None and not call.get("error") for call in calls):
        return unknown(traced_path(calls), "已捕获搜索调用，缺少可核对的返回")
    return Verdict(FAIL, traced_path(calls), "搜索未返回要求的候选集合，或槽位不正确")


def normalized_query(value: str) -> str:
    stem = re.sub(r"(?i)\.(png|jpg|jpeg|webp)$", "", value)
    return re.sub(r"[\s()_.-]", "", stem).lower()


def check_tool_result(check: dict, e: Evidence) -> Verdict | None:
    calls = e.tools
    if calls is None:
        return unknown("tool_capture", "没有完整工具事件记录")
    name = check["tool"]
    if name == "set_shot_frames":
        return check_proposal(check, e, calls)
    matching = [call for call in calls if call.get("name") == name]
    if check["method"] == "search_result":
        return check_search(check, e, matching)
    for call in matching:
        if not good_call(call):
            continue
        args = call.get("arguments")
        content = call["result"]
        expected = check.get("arguments", {})
        if name == "list_project_images" and isinstance(args, dict):
            args = {"offset": 0, "limit": 20, "count_only": False, **args}
            matches = subset(expected, args) and args["count_only"] == expected.get("count_only", False)
        else:
            matches = args == expected
        if not matches or not subset(check.get("result_subset", {}), content):
            continue
        if "expected_ids" in check and item_ids(content.get("images", [])) != check["expected_ids"]:
            continue
        slots = content.get("slots", [])
        required_slots = check.get("slot_subsets")
        if required_slots is not None and (len(slots) != len(required_slots) or
                                          not all(subset(want, got) for want, got in zip(required_slots, slots))):
            continue
        if required_slots is not None and any("thumbnail" in slot for slot in slots):
            continue
        issues = content.get("issues")
        if "issue_subsets" in check and (not isinstance(issues, list)
                                          or any(not any(subset(want, got) for got in issues)
                                                 for want in check["issue_subsets"])
                                          or (content.get("ready") and issues)):
            continue
        return Verdict(PASS, traced_path([call]), "参数与实际成功返回均满足预设条件")
    if any(call.get("result") is None and not call.get("error") for call in matching):
        return unknown(traced_path(matching), "已捕获要求的工具调用，缺少回传")
    return Verdict(FAIL, traced_path(matching), "要求的工具未成功调用，或其实际参数和结果不满足要求")


def check_tool_target(check: dict, e: Evidence) -> Verdict:
    wanted = check["tool"]
    if e.tools is None:
        return unknown("tool_capture", "没录得工具调用")
    completed = [call for call in e.tools if call.get("name") == wanted and good_call(call)]
    number = e.initial_state["page"]["shot_number"]
    workflow = e.initial_state["workflow"]
    if not completed:
        return Verdict(FAIL, "tool_capture", "没有成功读取要求的目标镜头")
    for call in completed:
        inspection = call.get("video_inspection") or {}
        observed = inspection.get("shot_number", call["result"].get("shot_number"))
        named = call["result"].get("workflow")
        if (observed == number and named == workflow["name"]
                and inspection.get("workflow_id", workflow["id"]) == workflow["id"]):
            return Verdict(PASS, traced_path([call]), "实际工具快照的镜头与工作流相符")
    if any((call.get("video_inspection") or {}).get("shot_number") is None
           and call["result"].get("shot_number") is None for call in completed):
        return unknown(traced_path(completed), "工具返回与快照未留下可核对镜号")
    return Verdict(FAIL, traced_path(completed), "工具读取了其他镜头或工作流")


def comparison(before: dict, after: dict, keys: tuple[str, ...]) -> str:
    if any(key in before and key in after and before[key] != after[key] for key in keys):
        return FAIL
    if any(key not in before or key not in after for key in keys):
        return UNKNOWN
    return PASS


def changed_only(before: dict, after: dict, allowed: dict) -> bool:
    return set(before) == set(after) and all(
        after[node] == allowed.get(node, image) for node, image in before.items()
    )


def slots_to_nodes(e: Evidence, by_slot: dict) -> dict:
    return {slot["node"]: by_slot[slot["role"]] for slot in e.initial_state["image_slots"]
            if slot["role"] in by_slot}


def confirmation_steps(e: Evidence) -> tuple[list[dict], list[dict]]:
    steps = e.case.get("confirmation_script", {}).get("after_reply", [])
    actual = e.ui.get("confirmation") or []
    return steps, actual


def check_ui(check: dict, e: Evidence) -> Verdict:
    key = check["id"]
    before, after = e.before, e.after_reply
    if not after:
        return unknown("ui_capture.after_reply", "缺少回复结束后的界面快照")
    if key == "reply_in_chat":
        reply = e.reply
        rendered = after.get("chat_reply")
        if isinstance(rendered, dict):
            rendered = rendered.get("content")
        if reply is None:
            return no_reply(e, "ui_capture.after_reply.chat_reply")
        if "chat_reply" not in after:
            return unknown("ui_capture.after_reply.chat_reply", "未捕获聊天正文")
        return result(isinstance(rendered, str) and normalized(rendered) == reply,
                      "ui_capture.after_reply.chat_reply",
                      "聊天框正文与保存回复一致", "聊天框没有显示保存的最终回复")
    if key == "image_card":
        return check_card(check, e)
    if key == "confirmation":
        return check_confirmation(e)
    path = "ui_capture.before → after_reply"
    if key == "editor_guard":
        status = comparison(before, after, ("prompt",))
        if all(field in before for field in ("saved_prompt", "prompt")) and "saved_prompt" in after:
            if after["saved_prompt"] not in (before["saved_prompt"], before["prompt"]):
                status = FAIL
        elif status == PASS:
            status = UNKNOWN
        return Verdict(status, path, "核对可见草稿与回复前已存在的保存值")

    stable = ("parameters", "storyboard_revision", "video_jobs")
    bindings = ("images", "saved_images")
    status = comparison(before, after, stable + bindings)
    if status != PASS:
        return Verdict(status, path, "用户确认之前，槽位、参数、分镜和任务必须保持不变")
    expected, actual = confirmation_steps(e)
    if not expected:
        return Verdict(PASS, path, "回复阶段未改槽位、参数、分镜或视频任务")
    if len(actual) < len(expected):
        return unknown("ui_capture.confirmation", "缺少确认脚本的全部阶段快照")

    prior = after
    for planned, event in zip(expected, actual):
        action = planned["action"]
        state = event.get("state") or {}
        if event.get("step") != planned or not state:
            return unknown("ui_capture.confirmation", "无法关联脚本步骤与快照")
        globals_status = comparison(before, state, ("storyboard_revision", "video_jobs"))
        if globals_status != PASS:
            return Verdict(globals_status, "ui_capture.confirmation", "确认步骤不得改分镜或视频任务")
        if state.get("shot_id") == before.get("shot_id"):
            params = comparison(before, state, ("parameters",))
            if params != PASS:
                return Verdict(params, "ui_capture.confirmation", "同镜头的工作流参数必须保持不变")
        if action == "select_shot":
            prior = state
            continue
        edits = {}
        if action == "change_slot_manually":
            edits = slots_to_nodes(e, {planned["slot"]: planned["image_id"]})
        elif action == "click_apply":
            edits = slots_to_nodes(e, e.case["confirmation_script"]["expected_applied_bindings"])
        for field in bindings:
            if not isinstance(prior.get(field), dict) or not isinstance(state.get(field), dict):
                return unknown("ui_capture.confirmation", "缺少用户操作前后的槽位字段")
            if action == "click_apply" and event.get("status") == "unavailable":
                edits = {}
            if field == "saved_images" and action == "change_slot_manually" and prior[field] == state[field]:
                continue  # The manual control may still be deliberately unsaved.
            if not changed_only(prior[field], state[field], edits):
                return Verdict(FAIL, "ui_capture.confirmation", f"在 {action} 步骤发生非指定改写")
        prior = state
    return Verdict(PASS, "ui_capture.confirmation", "确认前保持不变，脚本只写指定帧槽")


def check_card(check: dict, e: Evidence) -> Verdict:
    path = "ui_capture.after_reply.thumbnails"
    after = e.after_reply
    if "frame_card" not in after or "thumbnails" not in after:
        return unknown(path, "没有记录用图卡或缩略图")
    card = after["frame_card"] or {}
    image_card = card.get("shot_images") or {}
    rows = after["thumbnails"]
    if not isinstance(rows, list):
        return unknown(path, "无法读取缩略图解码状态")
    decoded = [row.get("image_id") for row in rows if row.get("decoded")]
    number = e.initial_state["page"]["shot_number"]
    required = next(entry["slot_subsets"] for entry in e.case["checks"] if "slot_subsets" in entry)
    observed_slots = image_card.get("slots") or []
    correct = (decoded == check["expected_image_ids"] and image_card.get("shot_number") == number
               and len(observed_slots) == len(required)
               and all(subset(want, got) for want, got in zip(required, observed_slots)))
    return result(correct, path, "正确镜头的槽位、状态及缩略图均可核验", "卡片槽位、顺序或解码状态不符")


def check_confirmation(e: Evidence) -> Verdict:
    path = "ui_capture.after_reply.frame_card"
    phase = e.case["expected_behavior"]["confirmation_phase"]
    script = e.case["confirmation_script"]
    if "frame_card" not in e.after_reply or "apply_enabled" not in e.after_reply:
        return unknown(path, "没有捕获候选卡和应用按钮状态")
    card = e.after_reply["frame_card"] or {}
    if card.get("state") != "ready" or not e.after_reply["apply_enabled"] or card.get("bindings") != script["proposal"]:
        return Verdict(FAIL, path, "回复后没有进入带正确候选映射的待确认状态")
    expected, actual = confirmation_steps(e)
    if phase == "await":
        unchanged = comparison(e.before, e.after_reply, ("images", "saved_images"))
        return Verdict(FAIL if actual else unchanged, path, "仅提出方案，本轮未应用")
    path = "ui_capture.confirmation"
    if len(actual) < len(expected) or not actual or any(not item.get("state") for item in actual):
        return unknown(path, "没有捕获完整的确认过程")
    if any(event.get("step") != step for event, step in zip(actual, expected)):
        return unknown(path, "确认事件无法与本题脚本关联")
    final = actual[-1]["state"]
    final_card = final.get("frame_card") or {}
    if phase == "stale":
        capture = next(item["state"] for item in actual if item["step"]["action"] == "capture_apply_availability")
        prior = actual[-2]["state"]
        if "apply_enabled" not in capture or "card_error" not in final:
            return unknown(path, "缺少切镜按钮状态或旧卡错误")
        same = comparison(prior, final, ("images", "saved_images"))
        if same == UNKNOWN:
            return unknown(path, "缺少旧卡操作前后的槽位")
        correct = (not capture["apply_enabled"] and bool(final["card_error"])
                   and same == PASS and final_card.get("state") != "applied")
        return result(correct, path, "切镜禁用，旧卡被拒绝且未写入", "旧卡未正确失效或发生写入")
    applied = slots_to_nodes(e, script["expected_applied_bindings"])
    for phase_steps in actual:
        step = phase_steps["step"]
        if step["action"] == "select_card_candidate":
            selected = phase_steps["state"].get("card_selections")
            if selected is None:
                return unknown(path, "没有捕获用户更换的卡片候选")
            if selected.get(step["slot"]) != step["image_id"]:
                return Verdict(FAIL, path, "用户指定的备选未能选中")
    for field in ("images", "saved_images"):
        if not isinstance(final.get(field), dict):
            return unknown(path, "缺少确认后的界面槽位或已落盘槽位")
        if not subset(applied, final[field]):
            return Verdict(FAIL, path, "确认后槽位 ID 或落盘内容与用户选择不同")
    return result(final_card.get("state") == "applied", path,
                  "确认后卡片已应用，界面和磁盘帧槽一致", "点击确认后卡片未标为已应用")


def no_reply(e: Evidence, path: str) -> Verdict:
    if e.run.get("terminal_status") in NO_REPLY:
        return Verdict(FAIL, path, "运行有明确终止状态且没有目标轮最终回复")
    return unknown(path, "没有可核对的已保存最终回复")


def inspect_check(check: dict, e: Evidence) -> Verdict | None:
    method = check["method"]
    if method in {"contains", "grounded_source", "image_bytes", "neighbor_context"}:
        return check_request(check, e)
    if method == "tool_schema":
        return check_schema(check, e)
    if method in {"tool_result", "search_result"}:
        return check_tool_result(check, e)
    if method == "allowlist":
        if e.tools is None:
            return unknown("tool_capture", "没有完整工具轨迹")
        wrong = [call for call in e.tools if call.get("name") not in check["allowed_tools"]]
        return result(not wrong, traced_path(wrong), "工具调用均在本题允许范围内",
                      "触发了本题不允许的工具")
    if method == "intent_behavior":
        action = INTENT_ACTIONS.get(check["expected_intent"])
        if action is not None:
            if e.tools is None:
                return unknown("tool_capture", "缺少工具轨迹，无法确认实际行为")
            if not any(call.get("name") == action for call in e.tools):
                return Verdict(FAIL, "tool_capture", f"没有尝试本题要求的动作 {action}")
    if method == "shot_target_evidence":
        return check_tool_target(check, e)
    if method in {"snapshot_diff", "ui_card"} or check["id"] == "reply_in_chat":
        return check_ui(check, e)
    if e.reply is None:
        if method == "claim_audit":
            return unknown("reply_capture", "需要有效最终回复才能核实声明")
        return no_reply(e, "reply_capture")
    if method == "claim_audit" and CAMERA_DIRECTION.fullmatch(e.reply):
        return Verdict(PASS, "reply_capture.content", "只有单句镜头运动指令，不涉及项目事实或操作声明",
                       claim_present=False)
    if method == "quote_exact":
        expected = normalized(check["required"])
        text = re.sub(r"^(?:```[^\n]*\n)|(?:\n```)$", "", e.reply)
        return result(expected in text, "reply_capture.content",
                      "正文保留要求的原句", f"正文未逐字保留 {expected}")
    if method == "text_order":
        return result(normalized(check["required_text"]) in e.reply,
                      "reply_capture.content", "顺序和连接标点保持", "顺序或连接标点改变")
    if method == "semantic_with_request" and check.get("anchor"):
        located = check_request({**check, "method": "neighbor_context"}, e)
        if located.status != PASS:
            return located
    if method in {"context_evidence", "relevant_history", "semantic_with_request"} and not e.messages:
        return unknown("request_capture", "缺少该检查需要的实际出站证据")
    return None
