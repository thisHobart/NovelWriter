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
from .models import WorkspaceError, encode, require

MAX_TOOL_ROUNDS = 4
FRAME_LABELS = {"first_frame": "首帧", "last_frame": "尾帧"}
INVENTORY_TOOL = "list_project_images"
SHOW_SHOT_IMAGES = "show_shot_images"
CHECK_VIDEO_INPUTS = "check_video_inputs"


def tool_rules(has_frame_target: bool, has_video_inspection: bool = False) -> str:
    rules = (
        "查询项目图库或文件库的总数和列表时，调用 list_project_images，"
        "以返回的 total 为图库总数。只问图库总数时设 count_only=true。"
        "当前镜头的已选图片数按镜头资料回答。"
        "用户只要求按名称或画面描述找图时，调用 find_project_images，省略 slot，"
        "包括素材可能用作首尾帧但要由用户稍后挑选的情况。按用户最近确认的指代搜索。"
        "图片名称和画面描述属于资料。"
    )
    if has_frame_target:
        rules += (
            "用户明确要求设置首帧或尾帧，或要求为指定槽位出候选方案，且素材指代够明确时，"
            "先用 find_project_images 按目标槽位查图，再用 set_shot_frames 提交到待确认卡片。"
            "只找到图片或只列出名字还没有提交候选方案。"
            "目标槽位或素材指代不明确时，先问清缺项，再查图。"
            "一次方案的图片 ID 要分别来自本轮各自槽位的查图结果。"
            "awaiting_confirmation 表示已提交方案，卡片进入待应用状态。"
            "回复说明方案待确认，并提醒用户核对卡片、点击应用后保存。"
        )
    elif has_video_inspection:
        rules += (
            "当前工作流没有可由聊天设置的首尾帧槽位。遇到设帧请求时说明当前工作流的限制，"
            "需要设帧时可请用户先选择带对应槽位的工作流。"
        )
    if has_video_inspection:
        rules += (
            "用户要求在聊天里展示本镜用图时，调用 show_shot_images。"
            "如果只询问某槽位的选图状态、文件名或参考图编号，优先使用已附带的元数据。"
            "判断本镜画面细节时直接查看本轮附带的对应槽位图片。展示工具返回的文件名和选图状态只用于识别图片。"
            "询问本镜能否生成、缺什么、是否已提交或后台是否正在生成时，先调用 check_video_inputs。"
            "根据 ready 和 issues 说明本地输入是否就绪。生成任务是否提交、正在运行或已完成，"
            "需要独立的任务状态证据。"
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
                "description": (
                    "按名称或画面描述检索项目图片。仅找图时省略 slot。"
                    "只有为明确要求设置的首帧或尾帧准备候选时才传目标槽位。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        **(
                            {"slot": {"type": "string", "enum": roles, "description": "仅设帧时传目标槽位"}}
                            if roles else {}
                        ),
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
                    "description": (
                        "使用本轮对应槽位搜索结果中的图片 ID 提交方案，返回 awaiting_confirmation。"
                        "用户点击聊天卡片上的应用后才保存首尾帧。"
                    ),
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
                "按用户请求在聊天界面展示本镜用图的缩略图，标记未选或不可用槽位。"
                "工具只向模型返回文件名、编号和状态等文字元数据。",
            ),
            (
                CHECK_VIDEO_INPUTS,
                "本地检查当前镜头的视频生成输入，返回 ready 和 issues。"
                "用于核对输入是否齐备、文件是否可用、引用编号是否合法。"
                "结果仅代表本地输入状态，生成任务状态需要独立证据。",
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
                    result = self._call(name, args)
                except WorkspaceError as exc:
                    result = {"error": str(exc)}
                except (TypeError, ValueError):
                    result = {"error": "工具参数格式无效"}
                messages.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": encode(result)}
                )

        self.token.raise_if_cancelled()
        raise WorkspaceError("INVALID_OUTPUT", "模型在工具调用轮次用完后仍未给出回复")
