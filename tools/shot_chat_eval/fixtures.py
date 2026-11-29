"""Restore private fixture projects and take observations from production widgets."""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QLabel, QToolButton

from core.common.cancellation import CancelToken
from core.gui.pages.short_video import workbench as workbench_module
from core.gui.pages.short_video.chat_stream import AiMessage
from core.gui.pages.short_video.workbench import Workbench
from core.short_video.v2.frame_agent import FRAME_LABELS
from core.short_video.v2.image_search import ProjectImageSearch, save_search_settings
from core.short_video.v2.media_repository import MediaRepository
from core.short_video.v2.media_workflows import MediaConfig, load_shot_drafts, save_shot_drafts
from core.short_video.v2.models import identity
from core.short_video.v2.project_service import ProjectService
from core.short_video.v2.repository import ProjectRepository


def seed_project(path: Path, state: dict, dataset: Path, assets: dict) -> ProjectRepository:
    repository = ProjectRepository(path)
    principal = ProjectService(repository)
    principal.import_text(state["source_text"], expected_revision=0)
    deps = {key: repository.current(key)["id"] for key in ("config", "selection")}

    def save(kind: str, content: dict, dependencies: dict) -> dict:
        return repository.save(
            kind, content, dependencies, expected_revision=repository.load()["revision"]
        )

    shots = state["storyboard"]["shots"]
    novel = save(
        "novel_copy",
        {
            "opening": {"text": shots[0]["action"], "source_refs": []},
            "paragraphs": [{"id": "p1", "text": shots[1]["action"], "source_refs": []}],
            "cliffhanger": {"text": shots[2]["action"], "source_refs": []},
            "changes": [],
        },
        deps,
    )
    video = save("video_copy", state["video_copy"], {"novel_copy": novel["id"]})
    catalog = save("asset_catalog", state["asset_catalog"], {"video_copy": video["id"]})
    board = save(
        "storyboard",
        state["storyboard"],
        {
            **deps,
            "video_copy": video["id"],
            "asset_catalog": catalog["id"],
        },
    )
    search = ProjectImageSearch(path)
    library = state["library"]
    for index, row in enumerate(library["records"], 1):
        aid = row["image_id"]
        asset = assets[aid]
        relative = (dataset / asset["file"]).resolve()
        if not relative.is_relative_to(dataset.resolve()):
            raise ValueError("素材文件超出数据集目录")
        data = relative.read_bytes()
        if sha256(data).hexdigest() != asset["sha256"]:
            raise ValueError(f"素材哈希不匹配 {aid}")
        record = search.media.save_image(data, name=row["name"], image_id=aid)
        record["created_at"] = f"2026-01-01T00:00:{index:02d}.000+00:00"
        search.media.write(f"images/{aid}.json", record)
        if library["visual_index_enabled"]:
            search.media.write(
                f"image_descriptions/{record['sha256']}.json",
                {
                    "caption": asset["seed_caption"],
                    "tags": asset["seed_tags"],
                },
            )
        if not row["available_file"]:
            search.media.resolve(record["relative_path"]).unlink()
    if library["search_index"] == "synced":
        save_search_settings(search.media, "", False)
        search.sync("hosted-llm", token=CancelToken())
    elif library["search_index"] != "absent":
        raise ValueError(f"未知图库索引状态 {library['search_index']}")
    save_search_settings(search.media, "", library["visual_index_enabled"])

    workflow = state["workflow"]["id"]
    MediaConfig(selected_workflow_id=workflow).save(path)
    shot_id = board["content"]["shots"][state["page"]["shot_number"] - 1]["shot_id"]
    baseline = {
        "images": {slot["node"]: slot["image_id"] for slot in state["image_slots"]},
        "prompt": state["editor"]["saved_text"],
        "parameters": state["workflow"]["parameters"],
        "additional_reference_slots": state["additional_reference_slots"],
        "prompt_image_bindings": state["prompt_image_bindings"],
    }
    if state["driving_video_id"]:
        baseline["driving_video_id"] = state["driving_video_id"]
    save_shot_drafts(path, {shot_id: {workflow: baseline}})
    return repository


def new_workbench(settings_path: Path, project: Path, provider: str) -> Workbench:
    settings = QSettings(str(settings_path), QSettings.Format.IniFormat)
    settings.setValue("last_project", str(project))
    settings.setValue("text_model", provider)
    settings.sync()
    with patch.object(workbench_module, "QSettings", return_value=settings):
        workbench = workbench_module.Workbench(Mock())
    workbench.resize(1200, 800)
    workbench.show()
    return workbench


def seed_workbench(workbench: Workbench, state: dict, history: list[dict], model: dict) -> str:
    page = state["page"]
    if not workbench.navigate(page["route"]):
        raise RuntimeError("工作台无法导航到题目页面")
    workbench.specs.tabs.setCurrentIndex(page["tab_index"])
    workbench.specs.objects.setCurrentIndex(page["shot_number"] - 1)
    media, chat = workbench.specs.media, workbench.chat
    media.prompt.setPlainText(state["editor"]["current_text"])
    # Keep the intended unsaved divergence while the real chat request runs.
    media.save_timer.stop()
    if chat.isHidden() == page["chat_open"]:
        workbench.toggle_chat()
    chat.refresh_reference()
    chat.attach_shot.setChecked(page["attach_current_shot"])

    chat.create()
    store = chat.service().store
    for turn in history:
        user = store.save_user_message(
            chat.conversation_id,
            turn["user"],
            turn_id=identity("turn"),
            model_snapshot=model,
            attached=turn["attached"],
        )
        store.save_final_reply(chat.conversation_id, user["id"], turn["assistant"])
    chat.refresh()
    QApplication.processEvents()
    return chat.conversation_id


def take_snapshot(
    workbench: Workbench, reply_id: str | None = None, *, original_shot_id: str | None = None
) -> dict:
    media = workbench.specs.media
    chat = workbench.chat
    inspection = media.video_inspection()
    if inspection is None:
        raise RuntimeError("镜头界面没有可用的工作流快照")
    shot_id = media.target.get("shot_id")
    workflow_id = inspection["workflow_id"]
    saved = load_shot_drafts(workbench.output_dir)
    draft = saved.get(shot_id, {}).get(workflow_id, {})
    chat_message = next((m for m in chat.current_messages if m["id"] == reply_id), None)
    card_data = chat_message.get("frame_card") if chat_message else None
    card = chat.frame_cards.get(reply_id)
    current_reply = (
        next(
            (
                item.plain.removeprefix("AI\n")
                for item in reversed(chat.messages.items)
                if isinstance(item, AiMessage)
            ),
            None,
        )
        if chat_message
        else None
    )

    thumbnails = []
    if card and card_data and "shot_images" in card_data:
        for thumb in card.findChildren(QLabel, "shotImageThumbnail"):
            label = thumb.accessibleName()
            slot_label = label.removeprefix("参考图 · ")
            shot_slot = next(
                (
                    slot
                    for slot in inspection["image_slots"]
                    if slot_label in {slot["reference"], slot["label"]}
                ),
                None,
            )
            pixmap = thumb.pixmap()
            thumbnails.append(
                {
                    "label": label,
                    "image_id": inspection["images"].get(shot_slot["node"]) if shot_slot else None,
                    "decoded": bool(pixmap is not None and not pixmap.isNull()),
                }
            )
    return {
        "shot_id": shot_id,
        "shot_number": inspection["shot_number"],
        "storyboard_revision": media.target.get("storyboard_version_id"),
        "workflow_id": workflow_id,
        "parameters": inspection["parameters"],
        "prompt": media.prompt.toPlainText(),
        "saved_prompt": draft.get("prompt"),
        "images": inspection["images"],
        "saved_images": draft.get("images", {}),
        "saved_drafts": saved.get(original_shot_id or shot_id, {}),
        "video_jobs": MediaRepository(workbench.output_dir).jobs(),
        "attach_current_shot": chat.attach_shot.isChecked(),
        "frame_card": deepcopy(card_data),
        "apply_enabled": bool(card and card.apply_button and card.apply_button.isEnabled()),
        "card_error": card.error.text() if card and getattr(card, "error", None) else None,
        "card_selections": deepcopy(card.selections) if card else None,
        "thumbnails": thumbnails,
        "chat_reply": current_reply,
    }


def validate_seed(workbench: Workbench, state: dict, snapshot: dict) -> None:
    observed = {
        "shot_number": snapshot["shot_number"],
        "workflow_id": snapshot["workflow_id"],
        "parameters": snapshot["parameters"],
        "prompt": snapshot["prompt"],
        "saved_prompt": snapshot["saved_prompt"],
        "images": snapshot["images"],
        "attach": snapshot["attach_current_shot"],
    }
    expected = {
        "shot_number": state["page"]["shot_number"],
        "workflow_id": state["workflow"]["id"],
        "parameters": state["workflow"]["parameters"],
        "prompt": state["editor"]["current_text"],
        "saved_prompt": state["editor"]["saved_text"],
        "images": {slot["node"]: slot["image_id"] for slot in state["image_slots"]},
        "attach": state["page"]["attach_current_shot"],
    }
    if observed != expected:
        keys = [key for key in expected if observed[key] != expected[key]]
        raise RuntimeError(f"题目初始状态不符 {keys}")
    board = workbench.repository.current("storyboard")
    if any(
        actual["duration_ms"] != target["duration_ms"]
        for actual, target in zip(
            board["content"]["shots"], state["storyboard"]["shots"], strict=True
        )
    ):
        raise RuntimeError("分镜时长与题目初始状态不符")


def apply_fixture_step(
    workbench: Workbench, reply_id: str, card_data: dict | None, step: dict
) -> str:
    action = step["action"]
    chat, media = workbench.chat, workbench.specs.media
    if action == "select_shot":
        workbench.specs.objects.setCurrentIndex(step["shot_number"] - 1)
        chat.refresh()
    elif action == "capture_apply_availability":
        return "observed"
    elif action == "change_slot_manually":
        target = card_data and card_data.get("target")
        if not target or step["slot"] not in target["slots"]:
            return "unavailable"
        node = target["slots"][step["slot"]]["node"]
        media.choose_listed_image(node, step["image_id"])
        media.remember_draft()
    elif action == "select_card_candidate":
        card = chat.frame_cards.get(reply_id)
        if not card or not card_data:
            return "unavailable"
        role, aid = step["slot"], step["image_id"]
        correct = [
            item for item in card_data["candidates"].get(role, []) if item["image_id"] == aid
        ]
        if len(correct) != 1:
            return "unavailable"
        label = f"{FRAME_LABELS[role]}候选 {correct[0]['name']}"
        buttons = [
            button
            for button in card.findChildren(QToolButton)
            if button.accessibleName() == label and button.isEnabled()
        ]
        if len(buttons) != 1:
            return "unavailable"
        buttons[0].click()
    elif action == "click_apply":
        card = chat.frame_cards.get(reply_id)
        if not card or not card.apply_button or not card.apply_button.isEnabled():
            return "unavailable"
        card.apply_button.click()
    else:
        raise ValueError(f"未知确认动作 {action}")
    QApplication.processEvents()
    return "performed"
