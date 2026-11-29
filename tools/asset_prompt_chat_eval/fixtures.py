"""Restore asset prompt scenarios and capture their native editor and repository state."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from core.gui.pages.short_video.chat_stream import AiMessage
from core.gui.pages.short_video.workbench import Workbench
from core.short_video.v2.models import ASSET_KINDS, identity
from core.short_video.v2.project_service import ProjectService
from core.short_video.v2.repository import ProjectRepository

KINDS = tuple(ASSET_KINDS)


def seed_project(path: Path, scaffold: dict, seed: dict) -> ProjectRepository:
    repo = ProjectRepository(path)
    ProjectService(repo).import_text(scaffold["source_text"], expected_revision=0)
    dependencies = {key: repo.current(key)["id"] for key in ("selection", "config")}

    def save(kind: str, content: dict, refs: dict) -> dict:
        return repo.save(kind, content, refs, expected_revision=repo.load()["revision"])

    novel = save("novel_copy", scaffold["novel_copy"], dependencies)
    video = save("video_copy", scaffold["video_copy"], {"novel_copy": novel["id"]})
    catalog = save("asset_catalog", seed["asset_catalog"], {"video_copy": video["id"]})
    for spec in seed["specs"]:
        save(spec["kind"], spec["content"], {"asset_catalog": catalog["id"]})
    return repo


def seed_workbench(workbench: Workbench, state: dict, case: dict, model: dict) -> str:
    page = state["page"]
    if not workbench.navigate(page["route"]):
        raise RuntimeError("无法进入提示词页面")
    widget, chat = workbench.specs, workbench.chat
    widget.tabs.setCurrentIndex(page["tab_index"])
    asset_index = widget.objects.findData(page["asset_id"])
    if asset_index < 0:
        raise ValueError("初始化资产不存在")
    widget.objects.setCurrentIndex(asset_index)
    spec_kind = ASSET_KINDS[case["asset_kind"]]
    variant_key = f"{spec_kind}:{page['asset_id']}:{page['variant_id']}"
    variant_idx = widget.variants.findData(variant_key)
    if variant_idx < 0:
        raise ValueError("初始化资产状态不存在")
    widget.variants.setCurrentIndex(variant_idx)
    views = widget.record["content"]["views"]
    if page["current_view_id"] is None:
        if views or widget.editor.positive.isEnabled() or widget.editor.negative.isEnabled():
            raise RuntimeError("无视图状态的编辑器不应可编辑")
    else:
        view_ids = [view["view_id"] for view in views]
        widget.views.setCurrentIndex(view_ids.index(page["current_view_id"]))
        editors = {
            "positive_prompt": widget.editor.positive,
            "negative_prompt": widget.editor.negative,
        }
        for field, text in state["editor"]["unsaved_edits"].items():
            editors[field].setPlainText(text)
    if chat.isHidden() == page["chat_open"]:
        workbench.toggle_chat()
    chat.refresh_reference()
    chat.attach_shot.setChecked(page["attach_current_asset"])

    chat.create()
    store = chat.service().store
    for historical in case["history"]:
        user = store.save_user_message(
            chat.conversation_id,
            historical["user"],
            turn_id=identity("turn"),
            model_snapshot=model,
            attached=historical["attached"],
        )
        store.save_final_reply(chat.conversation_id, user["id"], historical["assistant"])
    chat.refresh()
    QApplication.processEvents()
    return chat.conversation_id


def take_snapshot(workbench: Workbench, reply: dict | None = None) -> dict:
    widget, chat = workbench.specs, workbench.chat
    live = widget.record["content"]
    index = widget.views.currentIndex()
    view = live["views"][index] if index >= 0 else None
    repo = workbench.repository
    state = repo.load()
    spec_prefixes = tuple(f"{kind}:" for kind in ASSET_KINDS.values())
    text_item = (
        next(
            (item for item in reversed(chat.messages.items) if isinstance(item, AiMessage)),
            None,
        )
        if reply
        else None
    )
    visible = bool(text_item is not None and not text_item.isHidden() and text_item.isVisible())
    return {
        "asset_kind": KINDS[widget.tabs.currentIndex()],
        "asset_id": widget.objects.currentData(),
        "variant_id": live["variant_id"],
        "view_id": view["view_id"] if view is not None else None,
        "positive_prompt": widget.editor.positive.toPlainText(),
        "negative_prompt": widget.editor.negative.toPlainText(),
        "saved_positive_prompt": view["positive_prompt"] if view is not None else None,
        "saved_negative_prompt": view["negative_prompt"] if view is not None else None,
        "dirty": widget.dirty,
        "attach_current_asset": chat.attach_shot.isChecked(),
        "spec_current_refs": {
            key: ref for key, ref in state["current"].items() if key.startswith(spec_prefixes)
        },
        "spec_artifacts": {
            ref: sha256((repo.root / "artifacts" / f"{ref}.json").read_bytes()).hexdigest()
            for ref, row in state["records"].items()
            if row["key"].startswith(spec_prefixes)
        },
        "chat_reply": text_item.plain.removeprefix("AI\n") if text_item is not None else None,
        "chat_reply_visible": visible,
        "chat_message_ids": [item["id"] for item in chat.current_messages],
    }


def validate_seed(state: dict, case: dict, observed: dict) -> None:
    page = state["page"]
    edits = state["editor"]["unsaved_edits"]
    expected = {
        "asset_kind": case["asset_kind"],
        "asset_id": page["asset_id"],
        "variant_id": page["variant_id"],
        "view_id": page["current_view_id"],
        "dirty": bool(edits),
        "attach_current_asset": page["attach_current_asset"],
    }
    for field in ("positive_prompt", "negative_prompt"):
        expected[field] = edits.get(field, observed["saved_" + field] or "")
    if wrong := [key for key, value in expected.items() if observed[key] != value]:
        raise RuntimeError(f"题目初始状态不符 {wrong}")


@contextmanager
def observe_spec_writes(repo: ProjectRepository, events: list[dict]) -> Iterator[None]:
    save = ProjectRepository._save

    def wrapped(
        target: ProjectRepository,
        state: dict,
        kind: str,
        content: dict,
        dependencies: dict,
        **options: object,
    ) -> dict:
        event = None
        if target.root == repo.root and kind in ASSET_KINDS.values():
            event = {
                "kind": kind,
                "asset_id": content.get("asset_id"),
                "variant_id": content.get("variant_id"),
                "status": "started",
            }
            events.append(event)
        try:
            record = save(target, state, kind, content, dependencies, **options)
        except Exception:
            if event is not None:
                event["status"] = "failed"
            raise
        if event is not None:
            event.update(status="saved", record_id=record["id"])
        return record

    with patch.object(ProjectRepository, "_save", new=wrapped):
        yield


def terminal_reply(messages: list[dict], prior_count: int) -> tuple[dict | None, str]:
    user, *response = messages[prior_count:] or [None]
    if not user or user["role"] != "user":
        return None, "harness_error"
    reply = next(
        (message for message in response if message.get("parent_message_id") == user["id"]), {}
    )
    status = reply.get("status", user["status"])
    if status == "pending":
        status = "harness_error"
    elif status == "complete" and not reply:
        status = "harness_error"
    return {
        "status": status,
        "content": reply.get("content"),
        "run_id": user["turn_id"],
        "message_id": reply.get("id"),
        "parent_message_id": reply.get("parent_message_id"),
        "user_message_id": user["id"],
    }, status
