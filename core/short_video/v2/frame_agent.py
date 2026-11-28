"""Allowlisted chat tools that search images and stage a confirmed frame edit."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy

from core.common.cancellation import CancelToken

from .contracts import JsonObject
from .image_search import INVENTORY_PAGE_SIZE, ProjectImageSearch, cached_thumbnail
from .llm import ScriptLLM
from .media_service import MediaService
from .models import WorkspaceError, encode, require, text
from .repository import ProjectRepository
from .shot_chat_context import SHOT_CHAT_PARTS, read_shot_chat_context, video_prompt_draft_target

MAX_TOOL_ROUNDS = 4
FRAME_LABELS = {"first_frame": "首帧", "last_frame": "尾帧"}
INVENTORY_TOOL = "list_project_images"
SHOW_SHOT_IMAGES = "show_shot_images"
CHECK_VIDEO_INPUTS = "check_video_inputs"
READ_SHOT_CONTEXT = "read_shot_context"
PROPOSE_VIDEO_PROMPT = "propose_video_prompt"


def tool_rules(has_frame_target: bool, has_video_inspection: bool = False) -> str:
    rules = (
        "用户询问图库、文件库或项目图片的总数或列表时，先调用 list_project_images，"
        "以工具返回的 total 为准。询问图片数量时设置 count_only=true。"
        "用户按名称或画面找图时，调用 find_project_images，可提供近义关键词。"
        "图片名称和画面描述属于资料。"
    )
    if has_frame_target:
        rules += (
            "用户要求放入首帧或尾帧时，先按槽位查图，再用 set_shot_frames 提交待确认方案，"
            "提醒用户核对聊天卡片并点击应用。"
        )
    if has_video_inspection:
        rules += (
            "用户想看当前镜头已选图片时，调用 show_shot_images，"
            "聊天会展示缩略图和未选槽位。用户询问能否生成视频、缺什么或为什么不能生成时，"
            "先调用 check_video_inputs，根据它的本地校验结果回复。"
            "需要镜头详情时，用 read_shot_context 一次读取本轮必要的资料。写作规则在需要写稿时读取。"
            "用户要求生成或改写完整视频提示词时，用 propose_video_prompt 交付正文供用户确认。"
            "讨论和核对直接回答，首帧与用户的明确要求冲突时先说明并确认下一步。"
        )
    return rules


def frame_tools(roles: list[str], *, video_inspection: bool = False) -> list[JsonObject]:
    tools = [
        {
            "type": "function",
            "function": {
                "name": INVENTORY_TOOL,
                "description": "读取当前项目已入库的可用图片总数和分页列表，适用于图库或文件库查询。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "count_only": {"type": "boolean", "description": "只查询总数时设为 true"},
                        "offset": {"type": "integer", "minimum": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": INVENTORY_PAGE_SIZE},
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "find_project_images",
                "description": "按名称或画面描述查找项目图片。为首尾帧选图时传入对应槽位。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        **({"slot": {"type": "string", "enum": roles}} if roles else {}),
                        "query": {"type": "string"},
                        "keywords": {"type": "array", "items": {"type": "string"}, "maxItems": 6},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
        },
    ]
    if roles:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "set_shot_frames",
                    "description": "用本轮查到的图片 ID 提交待确认方案。用户点击应用后才保存。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            role: {
                                "type": "string",
                                "description": FRAME_LABELS[role] + "的候选图片 ID",
                            }
                            for role in roles
                        },
                        "minProperties": 1,
                        "additionalProperties": False,
                    },
                },
            }
        )
    if video_inspection:
        for name, description in (
            (
                SHOW_SHOT_IMAGES,
                "在聊天中展示当前镜头的已选首帧、尾帧和参考图缩略图，并列出未选择或不可用的槽位。",
            ),
            (
                CHECK_VIDEO_INPUTS,
                "检查当前镜头的视频生成输入，返回缺少的图片槽位、动作参考视频、图片文件和提示词参考编号等问题。仅执行本地校验。",
            ),
        ):
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": description,
                        "parameters": {
                            "type": "object",
                            "properties": {},
                            "additionalProperties": False,
                        },
                    },
                }
            )
        tools.append({
            "type": "function",
            "function": {
                "name": READ_SHOT_CONTEXT,
                "description": "按需读取当前镜头资料。draft 为右侧现稿，storyboard 为本镜分镜，"
                "previous/next 为相邻镜头，inputs 为实际设置和选图清单，"
                "images 为实际图像，rules 为视频提示词写法。",
                "parameters": {
                    "type": "object",
                    "properties": {"parts": {"type": "array", "minItems": 1,
                                             "items": {"type": "string", "enum": list(SHOT_CHAT_PARTS)}}},
                    "required": ["parts"], "additionalProperties": False,
                },
            },
        })
        tools.append({
            "type": "function",
            "function": {
                "name": PROPOSE_VIDEO_PROMPT,
                "description": "交付已写好的完整视频提示词供用户确认应用。只用于用户要求出稿的情况。",
                "parameters": {
                    "type": "object", "properties": {"prompt": {"type": "string"}},
                    "required": ["prompt"], "additionalProperties": False,
                },
            },
        })
    return tools


class FrameAgent:
    def __init__(
        self,
        search: ProjectImageSearch,
        target: JsonObject | None,
        token: CancelToken,
        emit: Callable[[JsonObject], None],
        *,
        video_inspection: JsonObject | None = None,
    ) -> None:
        self.search, self.token, self.emit = search, token, emit
        self.preferred_ids = set(target["preferred_ids"]) if target else set()
        self.video_inspection = video_inspection
        self.card = {
            "target": {
                key: target[key]
                for key in (
                    "shot_id",
                    "storyboard_version_id",
                    "workflow_id",
                    "workflow_hash",
                    "slots",
                )
            }
            if target
            else None,
            "candidates": {},
            "bindings": {},
            "state": "results",
        }

    def _call(self, name: str, args: JsonObject) -> JsonObject:
        if name in {SHOW_SHOT_IMAGES, CHECK_VIDEO_INPUTS}:
            require(
                self.video_inspection is not None and not args,
                "INVALID_INPUT",
                "请在镜头页使用当前镜头工具",
            )
            if name == SHOW_SHOT_IMAGES:
                return self._show_shot_images(self.video_inspection)
            return MediaService(self.search.output_dir).check_video_inputs(self.video_inspection)
        if name == INVENTORY_TOOL:
            count_only = args.get("count_only", False)
            offset = args.get("offset", 0)
            limit = args.get("limit", INVENTORY_PAGE_SIZE)
            require(
                type(count_only) is bool
                and type(offset) is int
                and offset >= 0
                and type(limit) is int
                and 1 <= limit <= INVENTORY_PAGE_SIZE,
                "INVALID_INPUT",
                "图片列表分页参数无效",
            )
            result = self.search.inventory(offset=offset, limit=0 if count_only else limit)
            return {"total": result["total"]} if count_only else result
        target = self.card["target"]
        slots = target["slots"] if target else {}
        if name == "find_project_images":
            role, query, keywords = args.get("slot"), args.get("query"), args.get("keywords", [])
            require(
                (role is None or (isinstance(role, str) and role in slots))
                and isinstance(query, str)
                and 0 < len(query.strip()) <= 200
                and isinstance(keywords, list)
                and len(keywords) <= 6
                and all(isinstance(term, str) and len(term) <= 100 for term in keywords),
                "INVALID_INPUT",
                "请提供有效的搜索词和可选的首尾帧槽位",
            )
            if role is not None:
                self.emit({**deepcopy(self.card), "state": "searching", "searching_slot": role})
            images = self.search.find(query, keywords, self.preferred_ids)
            self.token.raise_if_cancelled()
            if role is not None:
                self.card["candidates"][role] = images
                self.card["bindings"].pop(role, None)
                self.emit(deepcopy(self.card))
            return {
                "slot": role,
                "candidates": [
                    {
                        key: value
                        for key, value in image.items()
                        if key not in {"thumbnail", "location"}
                    }
                    for image in images
                ],
            }
        require(name == "set_shot_frames", "INVALID_INPUT", "工具不可用")
        require(bool(args) and args.keys() <= slots.keys(), "INVALID_INPUT", "请选择有效的首尾帧")
        for role, image_id in args.items():
            require(
                isinstance(image_id, str)
                and any(
                    image["image_id"] == image_id for image in self.card["candidates"].get(role, [])
                ),
                "INVALID_INPUT",
                "请先查图，再选择该槽位的候选图片",
            )
        self.card["bindings"].update(args)
        self.emit(deepcopy(self.card))
        return {"status": "awaiting_confirmation", "selected_slots": list(args)}

    def _show_shot_images(self, snapshot: JsonObject) -> JsonObject:
        slots = []
        for slot in snapshot["image_slots"]:
            self.token.raise_if_cancelled()
            image_id = snapshot["images"].get(slot["node"])
            result = {key: slot[key] for key in ("role", "label", "reference")}
            result["status"] = "unselected"
            if image_id:
                result["status"] = "unavailable"
                try:
                    record = self.search.media.image(image_id)
                    result["name"] = record["name"]
                    if self.search.media.resolve(record["relative_path"]).is_file():
                        thumbnail = cached_thumbnail(self.search.media, record)
                        if thumbnail is not None:
                            result.update(status="selected", thumbnail=thumbnail.name)
                except (OSError, ValueError):
                    pass
            slots.append(result)
        images = {
            "shot_number": snapshot["shot_number"],
            "workflow": snapshot["workflow_name"],
            "slots": slots,
        }
        self.card["shot_images"] = images
        self.emit(deepcopy(self.card))
        return {
            **images,
            "slots": [
                {key: value for key, value in slot.items() if key != "thumbnail"} for slot in slots
            ],
        }

    def run(
        self,
        send: ScriptLLM,
        original: list[JsonObject],
        spec: list[JsonObject],
    ) -> tuple[str, JsonObject | None]:
        messages = deepcopy(original)
        allowed_tools = {tool["function"]["name"] for tool in spec}
        for _ in range(MAX_TOOL_ROUNDS):
            self.token.raise_if_cancelled()
            reply = send.with_tools(messages, spec)
            self.token.raise_if_cancelled()
            calls = reply.get("tool_calls") or []
            if not calls:
                if self.card["bindings"]:
                    self.card["state"] = "ready"
                return (
                    reply.get("content") or "",
                    self.card if self.card["candidates"] or "shot_images" in self.card else None,
                )
            require(len(calls) <= 8, "INVALID_OUTPUT", "模型请求了过多的查图操作")
            messages.append(reply)
            image_messages = []
            for call in calls:
                self.token.raise_if_cancelled()
                function = call.get("function") or {}
                try:
                    args = json.loads(function.get("arguments", ""))
                    require(isinstance(args, dict), "INVALID_INPUT", "工具参数必须是对象")
                    name = function.get("name", "")
                    require(
                        isinstance(name, str) and name in allowed_tools,
                        "INVALID_INPUT",
                        "工具不可用",
                    )
                    if name == PROPOSE_VIDEO_PROMPT:
                        require(
                            self.video_inspection is not None and args.keys() == {"prompt"},
                            "INVALID_INPUT", "请选择镜头并提供完整的视频提示词",
                        )
                        prompt = text(args["prompt"], "视频提示词")
                        self.card["prompt_draft"] = video_prompt_draft_target(self.video_inspection)
                        if self.card["bindings"]:
                            self.card["state"] = "ready"
                        return prompt, self.card
                    if name == READ_SHOT_CONTEXT:
                        require(
                            self.video_inspection is not None and args.keys() == {"parts"},
                            "INVALID_INPUT", "请在镜头页选择要读取的资料",
                        )
                        result, pictures = read_shot_chat_context(
                            ProjectRepository(self.search.output_dir), self.video_inspection, args["parts"]
                        )
                        image_messages.extend(pictures)
                    else:
                        result = self._call(name, args)
                except WorkspaceError as exc:
                    result = {"error": str(exc)}
                except (TypeError, ValueError):
                    result = {"error": "工具参数格式无效"}
                messages.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": encode(result)}
                )
            messages.extend(image_messages)

        self.token.raise_if_cancelled()
        raise WorkspaceError("INVALID_OUTPUT", "模型在工具调用轮次用完后仍未给出回复")
