"""Project image indexing and verified frame changes from the chat UI."""

import base64
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI
from PySide6.QtCore import QMimeData, QUrl
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QToolButton
from test_video_page_refresh import offline, scenario, ui  # noqa: F401
from test_video_v2_repository import novel, project, prompt_project  # noqa: F401

from core.common import api_providers
from core.common.cancellation import CancelToken
from core.gui.pages.short_video.frame_search_card import FrameSearchCard
from core.gui.pages.short_video.request_preview import RequestPreviewDialog
from core.short_video.v2 import image_search
from core.short_video.v2.chat_images import ChatImages
from core.short_video.v2.contracts import JsonObject, ModelRequest
from core.short_video.v2.conversation import ConversationService
from core.short_video.v2.conversation_store import ConversationStore
from core.short_video.v2.image_search import ProjectImageSearch, save_search_settings
from core.short_video.v2.llm import ScriptLLM
from core.short_video.v2.media_service import MediaService
from core.short_video.v2.media_workflows import H3_MOTION_WORKFLOW_ID, MediaConfig, load_shot_drafts
from core.short_video.v2.models import WorkspaceError
from core.short_video.v2.repository import ProjectRepository


def put_image(path: Path, color: str, edge: int = 32) -> Path:
    image = QImage(edge, 32, QImage.Format_RGB32)
    image.fill(QColor(color))
    assert image.save(str(path))
    return path


def image_payloads(content: list[JsonObject]) -> list[tuple[str, bytes]]:
    """Read the label and raw bytes from each image part seen by the model."""
    pictures = []
    for index, part in enumerate(content):
        if part["type"] == "image_url":
            header, encoded = part["image_url"]["url"].split(",", 1)
            assert header == "data:image/png;base64"
            label = content[index - 1]
            assert label["type"] == "text"
            pictures.append((label["text"], base64.b64decode(encoded)))
    return pictures


def wait_until(condition: Callable[[], bool]) -> None:
    for _ in range(300):
        QApplication.processEvents()
        if condition():
            return
        time.sleep(0.01)
    assert condition()


def test_folder_sync_reuses_assets_and_handles_replacement_and_deletion(tmp_path: Path) -> None:
    directory = tmp_path / "incoming"
    directory.mkdir()
    path = put_image(directory / "巷口远景.png", "red", 1600)
    search = ProjectImageSearch(tmp_path / "project")
    save_search_settings(search.media, str(directory), False)

    def sync() -> JsonObject:
        return search.sync("hosted-llm", token=CancelToken())

    assert sync()["count"] == 1
    assert search.inventory()["total"] == 1
    original = search.find("巷口远景", [], set())[0]
    assert search.is_available(original["image_id"])
    thumbnail = search.media.resolve(f"image_thumbnails/{original['thumbnail']}")
    assert QImage(str(thumbnail)).width() == 512
    original_stamp = thumbnail.stat().st_mtime_ns
    assert sync()["count"] == 1
    assert search.find("巷口远景", [], set())[0]["image_id"] == original["image_id"]
    assert thumbnail.stat().st_mtime_ns == original_stamp

    put_image(path, "blue", 1610)
    assert not search.is_available(original["image_id"])
    assert sync()["count"] == 1
    replacement = search.find("巷口远景", [], set())[0]
    assert replacement["image_id"] != original["image_id"]
    assert search.media.image(original["image_id"])
    path.unlink()
    assert search.inventory()["total"] == 0
    assert sync()["count"] == 0
    assert search.find("巷口远景", [], set()) == []
    assert search.media.image(replacement["image_id"])


def test_shared_parent_scan_skips_the_other_projects_library(tmp_path: Path) -> None:
    first, second = ProjectImageSearch(tmp_path / "first"), ProjectImageSearch(tmp_path / "second")
    loose = put_image(tmp_path / "手动素材.png", "red")
    private = put_image(tmp_path / "项目私有.png", "blue")
    first.media.import_image(private)
    private.unlink()

    with pytest.raises(WorkspaceError, match="独立的素材文件夹"):
        save_search_settings(second.media, str(first.media.resolve("images")), False)
    save_search_settings(second.media, str(tmp_path), False)
    assert second.sync("hosted-llm", token=CancelToken())["count"] == 1
    assert [item["name"] for item in second.media.images()] == [loose.name]
    assert not second.find("项目私有", [], set())


def test_visual_recognition_uses_current_model_and_reuses_cached_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search = ProjectImageSearch(tmp_path)
    path = put_image(tmp_path / "IMG_3047.jpg", "blue")
    record = search.media.import_image(path)
    save_search_settings(search.media, "", True)
    monkeypatch.setattr(image_search, "capture_model_snapshot", lambda model: {"model": model})
    monkeypatch.setattr(image_search, "validate_model_snapshot", lambda _: None)
    calls = []

    def caption(messages: ModelRequest) -> str:
        calls.append(messages)
        if len(calls) == 1:
            raise RuntimeError("image input rejected")
        return '{"caption":"夜晚的巷口远景","tags":["全景","街巷"]}'

    def sync(retry: bool = False) -> JsonObject:
        return search.sync(
            "qwen",
            token=CancelToken(),
            transport=caption,
            retry_recognition=retry,
        )

    assert "待重试" in sync()["warning"]
    assert search.find("IMG_3047", [], set())[0]["image_id"] == record["image_id"]
    sync()
    assert len(calls) == 1
    assert sync(retry=True)["pending"] == 0
    assert calls[-1][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert search.find("巷口全景", [], set())[0]["image_id"] == record["image_id"]
    sync()
    assert len(calls) == 2
    save_search_settings(search.media, "", False)
    assert search.find("巷口全景", [], set()) == []


def test_image_inventory_pages(tmp_path: Path) -> None:
    search = ProjectImageSearch(tmp_path)
    data = put_image(tmp_path / "素材.png", "blue").read_bytes()
    for index in range(3):
        search.media.save_image(data, name=f"素材{index}.png")
    first = search.inventory(limit=2)
    second = search.inventory(offset=first["next_offset"], limit=2)
    assert first["total"] == second["total"] == 3
    assert second["offset"] == 2 and second["next_offset"] is None
    assert {item["image_id"] for item in first["images"]}.isdisjoint(
        item["image_id"] for item in second["images"]
    )


@pytest.mark.parametrize("model_behavior", ["count", "list", "plain_reply", "tool_error"])
def test_chat_reads_inventory_only_on_model_tool_call(
    ui: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    model_behavior: str,
) -> None:
    workbench = ui.workbench
    chat = workbench.chat
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    search = ProjectImageSearch(workbench.output_dir)
    for name in ("01-崖顶俯视", "02-触水浪花", "03-远岸"):
        search.media.import_image(put_image(Path(workbench.output_dir) / f"{name}.png", "blue"))
    hidden = search.media.import_image(put_image(Path(workbench.output_dir) / "隐藏.png", "red"))
    search.media.set_image_hidden(hidden["image_id"], True)
    assert not search.database.is_file()
    requests = []
    lookups = []
    inventory = ProjectImageSearch.inventory

    def read_inventory(
        self: ProjectImageSearch,
        *,
        offset: int = 0,
        limit: int = 20,
    ) -> JsonObject:
        lookups.append((offset, limit))
        return inventory(self, offset=offset, limit=limit)

    monkeypatch.setattr(ProjectImageSearch, "inventory", read_inventory)

    def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if model_behavior == "tool_error":
            return httpx.Response(400, json={"error": {"message": "tools are unsupported"}})
        message = {"role": "assistant", "content": "需要先查看素材。"}
        if model_behavior in {"count", "list"} and len(requests) == 1:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "inventory_call",
                        "type": "function",
                        "function": {
                            "name": "list_project_images",
                            "arguments": '{"count_only":true}'
                            if model_behavior == "count"
                            else '{"offset":1,"limit":1}',
                        },
                    }
                ],
            }
        elif model_behavior in {"count", "list"}:
            result = json.loads(payload["messages"][-1]["content"])
            message["content"] = (
                f"查到 {result['total']} 张图片。"
                if model_behavior == "count"
                else f"查到图片 {result['images'][0]['name']}。"
            )
        return httpx.Response(
            200,
            json={
                "id": "mock-completion",
                "object": "chat.completion",
                "created": 0,
                "model": "offline",
                "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            },
        )

    def client(**options: object) -> AsyncOpenAI:
        return AsyncOpenAI(
            **options, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
        )

    monkeypatch.setattr(api_providers, "AsyncOpenAI", client)
    monkeypatch.setattr(
        api_providers,
        "get_config",
        lambda _: SimpleNamespace(
            api_key="test", base_url="https://example.test/v1", model="offline"
        ),
    )
    question = "查看文件库" if model_behavior == "list" else "文件库中有多少张图片"
    chat.input.setPlainText(question)
    context, attached = chat.request_preview()
    assert attached
    assert [tool["function"]["name"] for tool in context.tools] == [
        "list_project_images",
        "find_project_images",
        "show_shot_images",
        "check_video_inputs",
    ]
    preview = RequestPreviewDialog(chat, context, 48000, attached=attached)
    panel = preview.findChild(QPlainTextEdit, "requestTools")
    assert json.loads(panel.toPlainText()) == {"tools": context.tools}
    chat.send()
    wait_until(lambda: not workbench.tasks.busy("text"))
    assert requests[0]["messages"] == context.request
    assert requests[0]["tools"] == context.tools
    assert "tool_choice" not in requests[0]
    if model_behavior == "count":
        assert lookups == [(0, 0)]
        assert requests[-1]["messages"][-1] == {
            "role": "tool",
            "tool_call_id": "inventory_call",
            "content": '{\n  "total": 3\n}',
        }
        assert chat.current_messages[-1]["content"] == "查到 3 张图片。"
    elif model_behavior == "list":
        assert lookups == [(1, 1)]
        result = json.loads(requests[-1]["messages"][-1]["content"])
        assert result["total"] == 3 and result["offset"] == 1 and len(result["images"]) == 1
        assert chat.current_messages[-1]["content"] == f"查到图片 {result['images'][0]['name']}。"
    else:
        assert len(requests) == 1 and lookups == []
        if model_behavior == "tool_error":
            assert chat.current_messages[-1]["status"] == "failed"
        else:
            assert chat.current_messages[-1]["content"] == "需要先查看素材。"
    chat.attach_shot.detach_button.click()
    chat.input.setPlainText(question)
    detached, attached = chat.request_preview()
    assert not detached.tools and not attached


def test_shot_inspection_sends_descriptions_and_displays_selected_images(
    ui: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workbench = ui.workbench
    MediaConfig(selected_workflow_id=H3_MOTION_WORKFLOW_ID).save(workbench.output_dir)
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    chat, media = workbench.chat, workbench.specs.media
    search = ProjectImageSearch(workbench.output_dir)
    path = put_image(Path(workbench.output_dir) / "巷口.png", "red")
    record = search.media.import_image(path)
    target = media.frame_target()
    media.choose_listed_image(target["slots"]["first_frame"]["node"], record["image_id"])
    media.prompt.setPlainText("<Video 1> <Picture 9> 缓慢推进")
    image_selection = media.image_selection()
    chat.input.setPlainText("查看当前的图片，再检查生成条件")
    context, attached = chat.request_preview()
    assert attached
    assert [tool["function"]["name"] for tool in context.tools] == [
        "list_project_images",
        "find_project_images",
        "set_shot_frames",
        "show_shot_images",
        "check_video_inputs",
    ]
    assert all(tool["function"]["description"] for tool in context.tools)
    assert [[image["label"] for image in group["images"]] for group in context.image_groups] == [
        ["首帧图片"]
    ]
    release = threading.Event()
    returned = {}

    def complete(
        self: ScriptLLM,
        messages: list[JsonObject],
        *,
        tools: list[JsonObject] | None = None,
        trace_prompt: ModelRequest | None = None,
    ) -> JsonObject:
        assert tools == context.tools
        assert messages[: len(context.request) - 1] == context.request[:-1]
        user = messages[len(context.request) - 1]
        assert user["role"] == "user"
        assert user["content"][0] == {"type": "text", "text": context.request[-1]["content"]}
        [(label, sent_bytes)] = image_payloads(user["content"])
        assert "首帧图片" in label and path.name in label
        assert sent_bytes == path.read_bytes()
        results = [item for item in messages if item["role"] == "tool"]
        if results:
            returned.update((item["tool_call_id"], json.loads(item["content"])) for item in results)
            assert release.wait(8)
            return {"role": "assistant", "content": "当前镜头用图和检查已完成。"}
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": name, "type": "function", "function": {"name": name, "arguments": "{}"}}
                for name in ("show_shot_images", "check_video_inputs")
            ],
        }

    monkeypatch.setattr(ScriptLLM, "_completion", complete)
    chat.send()
    try:
        wait_until(
            lambda: any(
                isinstance(item, FrameSearchCard) and item.plain == "第 1 镜用图"
                for item in chat.messages.items
            )
        )
        live = next(item for item in chat.messages.items if isinstance(item, FrameSearchCard))
        assert not live.findChild(QLabel, "shotImageThumbnail").pixmap().isNull()
        assert any("尾帧图片\n未选择" == label.text() for label in live.findChildren(QLabel))
        assert workbench.tasks.busy("text")
    finally:
        release.set()
        wait_until(lambda: not workbench.tasks.busy("text"))

    contents = returned["show_shot_images"]
    assert all("thumbnail" not in slot for slot in contents["slots"])
    assert any(slot.get("name") == path.name for slot in contents["slots"])
    issues = {issue["field"]: issue for issue in returned["check_video_inputs"]["issues"]}
    assert issues["image_slots"]["missing_slots"] == ["尾帧图片"]
    assert "动作捕获视频" in issues["driving_video"]["message"]
    assert issues["picture_reference"]["picture_number"] == 9
    assert not returned["check_video_inputs"]["ready"]
    assert search.media.jobs() == []
    assert media.image_selection() == image_selection
    assert "data:image/" not in json.dumps(ui.repository.load()["runs"])
    assert (
        "shot_images"
        in chat.service().store.get(chat.conversation_id)["messages"][-1]["frame_card"]
    )

    snapshot = media.video_inspection()
    snapshot["images"][target["slots"]["last_frame"]["node"]] = record["image_id"]
    snapshot["prompt"] = "<Video 1> 缓慢推进"
    clip = Path(workbench.output_dir) / "动作.mp4"
    clip.write_bytes(b"\0\0\0\x0cftypmp42")
    snapshot["driving_video_id"] = search.media.import_driving_video(clip)["video_id"]
    service = MediaService(workbench.output_dir)
    assert service.check_video_inputs(snapshot)["ready"]
    assert search.media.jobs() == []

    search.media.resolve(record["relative_path"]).unlink()
    missing = service.check_video_inputs(media.video_inspection())
    assert ("image", "首帧图片") in {
        (issue["field"], issue.get("slot")) for issue in missing["issues"]
    }


def test_shot_chat_delivers_edits_and_followups_as_normal_replies(
    ui: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    workbench, chat = ui.workbench, ui.workbench.chat
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    media = workbench.specs.media
    original = "环绕人物。保留我手改的水面反光。"
    draft = "缓慢推进。保留我手改的水面反光。"
    lowered = "低机位缓慢推进。保留我手改的水面反光。"
    raised = "高机位环绕人物。保留我手改的水面反光。"
    replies = iter((draft, lowered, raised))
    media.prompt.setPlainText(original)
    requests = []

    def complete(
        self: ScriptLLM, messages: list[JsonObject], *, tools: list[JsonObject] | None = None,
        trace_prompt: ModelRequest | None = None,
    ) -> JsonObject:
        assert tools is None
        requests.append(messages)
        return {"role": "assistant", "content": next(replies)}

    monkeypatch.setattr(ScriptLLM, "_completion", complete)
    chat.input.setPlainText("右侧这稿只改运镜，改成缓慢推进")
    preview, attached = chat.request_preview()
    assert attached and not preview.tools
    chat.send()
    wait_until(lambda: not workbench.tasks.busy("text"))
    history = chat.service().store.get(chat.conversation_id)["messages"]
    assert requests[0] == preview.request and original in requests[0][-1]["content"]
    assert history[-1]["content"] == draft and "frame_card" not in history[-1]

    chat.input.setPlainText("刚才聊天那版再低一点")
    chat.send()
    wait_until(lambda: not workbench.tasks.busy("text"))
    assert {"role": "assistant", "content": draft} in requests[1]
    assert original not in requests[1][-1]["content"]
    history = chat.service().store.get(chat.conversation_id)["messages"]
    assert history[-1]["content"] == lowered and "frame_card" not in history[-1]

    chat.input.setPlainText("把刚才那版先放一边，右边这份只改成高机位。")
    chat.send()
    wait_until(lambda: not workbench.tasks.busy("text"))
    assert {"role": "assistant", "content": lowered} in requests[2]
    assert original in requests[2][-1]["content"]
    assert "本镜的分镜" not in requests[2][-1]["content"]
    history = chat.service().store.get(chat.conversation_id)["messages"]
    assert history[-1]["content"] == raised
    assert media.prompt.toPlainText() == original


@pytest.mark.parametrize(
    ("question", "uses_storyboard"),
    [
        ("起新稿，缓慢跟拍雨夜打伞的人。图也要看：<Picture 1> 的主体在哪边？", False),
        ("起新稿，缓慢跟拍雨夜打伞的人。", False),
        ("按本镜分镜写一版视频提示词。", True),
    ],
)
def test_shot_chat_draft_includes_selected_pixels_without_requiring_a_keyword(
    ui: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    question: str,
    uses_storyboard: bool,
) -> None:
    workbench, chat = ui.workbench, ui.workbench.chat
    MediaConfig(selected_workflow_id="minimax-first-last").save(workbench.output_dir)
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    media = workbench.specs.media
    search = ProjectImageSearch(workbench.output_dir)
    frame_target = media.frame_target()
    assert frame_target is not None
    frame_slots = frame_target["slots"]
    bindings = [
        ("<Picture 1>", "雨巷", "blue", "137"),
        ("首帧图片", "开场", "red", frame_slots["first_frame"]["node"]),
        ("尾帧图片", "结束", "green", frame_slots["last_frame"]["node"]),
    ]
    selected = []
    for label, name, color, node in bindings:
        source = put_image(Path(workbench.output_dir) / f"{name}.png", color)
        selected.append((label, source.name, source.read_bytes()))
        image = search.media.import_image(source)
        media.use_image(image["image_id"], node)
    media.prompt.setPlainText("这里是手写的旧项目提示词。")
    sent = []
    draft = "<Picture 1> 雨巷里镜头缓慢推进。"

    def complete(
        self: ScriptLLM, messages: list[JsonObject], *, tools: list[JsonObject] | None = None,
        trace_prompt: ModelRequest | None = None,
    ) -> JsonObject:
        assert tools is None
        sent.append(messages[-1]["content"])
        return {"role": "assistant", "content": draft}

    monkeypatch.setattr(ScriptLLM, "_completion", complete)
    chat.input.setPlainText(question)
    preview, attached = chat.request_preview()
    assert attached
    assert [image["label"] for group in preview.image_groups for image in group["images"]] == [
        label for label, _, _ in selected
    ]
    chat.send()
    wait_until(lambda: not workbench.tasks.busy("text"))

    (content,) = sent
    assert isinstance(content, list)
    request_text = content[0]["text"]
    assert request_text == preview.request[-1]["content"]
    for (label, name, source), (sent_label, sent_bytes) in zip(
        selected, image_payloads(content), strict=True
    ):
        assert label in sent_label and name in sent_label
        assert sent_bytes == source
    assert question in request_text
    assert "旧项目提示词" not in request_text
    assert ("本镜的分镜" in request_text) == uses_storyboard
    assert "<Picture 1>：雨巷" in request_text
    assert "data:image/" not in json.dumps(ui.repository.load()["runs"])
    reply = chat.service().store.get(chat.conversation_id)["messages"][-1]
    assert reply["content"] == draft and "frame_card" not in reply


def test_chat_sends_right_and_upload_groups_then_reuses_only_the_chosen_group(
    ui: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workbench, chat = ui.workbench, ui.workbench.chat
    MediaConfig(selected_workflow_id="minimax-first-last").save(workbench.output_dir)
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    media = workbench.specs.media
    project_images = ProjectImageSearch(workbench.output_dir).media
    right = put_image(tmp_path / "蓝色右图.png", "blue")
    asset = project_images.import_image(right)
    assert chat.attach_shot_images.isHidden()
    media.use_image(asset["image_id"], "137")
    assert not chat.attach_shot_images.isHidden() and chat.attach_shot_images.isChecked()
    selection = media.image_selection()

    uploaded = []
    for label, color in (("方案 A", "red"), ("方案 B", "green")):
        folder = tmp_path / label
        folder.mkdir()
        file = put_image(folder / "构图.png", color)
        uploaded.append(file.read_bytes())
        chat.add_image_files([str(file)], group_label=label)
        file.unlink()

    sent = []

    def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert any(tool["function"]["name"] == "show_shot_images" for tool in payload["tools"])
        sent.append(payload["messages"])
        return httpx.Response(200, json={
            "id": "mock-multimodal", "object": "chat.completion", "created": 0, "model": "offline",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "我看到了本轮的图片。",
            }}],
        })

    def client(**options: object) -> AsyncOpenAI:
        return AsyncOpenAI(
            **options, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
        )

    monkeypatch.setattr(api_providers, "AsyncOpenAI", client)
    monkeypatch.setattr(
        api_providers, "get_config",
        lambda _: SimpleNamespace(api_key="test", base_url="https://example.test/v1", model="offline"),
    )
    preview, attached = chat.request_preview()
    assert attached
    assert [group["source"] for group in preview.image_groups] == ["shot", "upload", "upload"]
    assert [group["label"] for group in preview.image_groups[1:]] == ["方案 A", "方案 B"]
    dialog = RequestPreviewDialog(
        chat, preview, 48000, attached=attached,
        image_path=ChatImages(workbench.output_dir).path,
    )
    thumbs = dialog.findChildren(QLabel, "chatImageThumbnail")
    assert len(thumbs) == 3 and all(not thumb.pixmap().isNull() for thumb in thumbs)

    # The composer intentionally contains no text. The sent turn still belongs to this shot.
    chat.send()
    wait_until(lambda: not workbench.tasks.busy("text"))
    first_content = sent[0][-1]["content"]
    assert [payload for _, payload in image_payloads(first_content)] == [
        right.read_bytes(), *uploaded,
    ]
    group_headers = [part["text"] for part in first_content if part["type"] == "text"]
    assert any("方案 A" in header for header in group_headers)
    assert any("方案 B" in header for header in group_headers)
    assert not chat.image_draft.groups
    reopened = ConversationStore(ui.repository).get(chat.conversation_id)
    first_turn = reopened["messages"][0]
    assert first_turn["content"] == ""
    assert first_turn["image_groups"] == preview.image_groups
    assert "data:image/" not in json.dumps(reopened)
    assert "data:image/" not in json.dumps(ui.repository.load()["runs"])

    # Draw the persisted user message again before selecting only the last group for the follow-up.
    chat.drawn_from = None
    chat.refresh()
    history_bubbles = [
        item for item in chat.messages.items if item.findChildren(QToolButton, "reuseChatImageGroup")
    ]
    (bubble,) = history_bubbles
    group_buttons = bubble.findChildren(QToolButton, "reuseChatImageGroup")
    assert len(group_buttons) == 3
    group_buttons[-1].click()
    chat.attach_shot_images.setChecked(False)
    chat.input.setPlainText("方案 B 的光线怎么调？")
    preview, attached = chat.request_preview()
    assert attached
    assert "蓝色右图" in preview.request[-1]["content"]
    assert len(preview.image_groups) == 1
    assert preview.image_groups[0]["source"] == "history"
    chat.send()
    wait_until(lambda: not workbench.tasks.busy("text"))

    followup = sent[1]
    assert all(isinstance(message["content"], str) for message in followup[:-1])
    [(label, payload)] = image_payloads(followup[-1]["content"])
    assert "构图.png" in label and payload == uploaded[1]
    assert media.image_selection() == selection
    assert [image["image_id"] for image in project_images.images()] == [asset["image_id"]]
    assert project_images.jobs() == []

    chat.attach_shot.detach_button.click()
    question = "只讨论这一句。"
    chat.input.setPlainText(question)
    preview, attached = chat.request_preview()
    assert not attached and not preview.image_groups
    assert preview.request[-1]["content"] == question


def test_clipboard_image_sends_when_page_attachment_is_closed(
    ui: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workbench, chat = ui.workbench, ui.workbench.chat
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    chat.attach_shot.detach_button.click()
    mime = QMimeData()
    screenshot = QImage(32, 24, QImage.Format_RGB32)
    screenshot.fill(QColor("magenta"))
    mime.setImageData(screenshot)
    chat.input.insertFromMimeData(mime)
    assert not chat.input.toPlainText()

    file = put_image(tmp_path / "拖入的图片.png", "yellow")
    drag = QMimeData()
    drag.setUrls([QUrl.fromLocalFile(str(file))])
    assert chat.input.canInsertFromMimeData(drag)
    chat.input.insertFromMimeData(drag)
    assert len(chat.image_draft.groups[0]["images"]) == 2
    remove = next(
        button for button in chat.image_draft.findChildren(QToolButton)
        if button.accessibleName() == f"移除 {file.name}"
    )
    remove.click()

    sent = []

    def complete(
        self: ScriptLLM,
        messages: list[JsonObject],
        *,
        tools: list[JsonObject] | None = None,
        trace_prompt: ModelRequest | None = None,
    ) -> JsonObject:
        assert tools is None
        sent.append(messages[-1]["content"])
        return {"role": "assistant", "content": "收到。"}

    monkeypatch.setattr(ScriptLLM, "_completion", complete)
    preview, attached = chat.request_preview()
    assert not attached and not preview.tools
    assert len(preview.image_groups) == 1
    assert len(preview.image_groups[0]["images"]) == 1
    chat.send()
    wait_until(lambda: not workbench.tasks.busy("text"))

    (content,) = sent
    [(_, payload)] = image_payloads(content)
    actual = QImage.fromData(payload)
    assert actual.size() == screenshot.size() and actual.pixelColor(0, 0) == QColor("magenta")


def test_prepared_chat_uses_frozen_shot_selection(
    ui: SimpleNamespace,  # noqa: F811
    tmp_path: Path,
) -> None:
    workbench, chat = ui.workbench, ui.workbench.chat
    MediaConfig(selected_workflow_id="minimax-first-last").save(workbench.output_dir)
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    media = workbench.specs.media
    project_images = ProjectImageSearch(workbench.output_dir).media
    old = put_image(tmp_path / "原图.png", "red")
    new = put_image(tmp_path / "新图.png", "blue")
    old_record = project_images.import_image(old)
    new_record = project_images.import_image(new)
    media.use_image(old_record["image_id"], "137")
    captured = []

    def transport(request: ModelRequest) -> str:
        captured.append(request)
        return "收到。"

    service = ConversationService(ui.repository, transport=transport)
    conversation = service.store.create()
    question = "说说画面效果。"
    attachment = chat.selected_attachment(question)
    command = service.prepare(
        conversation["id"], question, attachment=attachment,
        video_inspection=media.video_inspection(),
    )
    media.use_image(new_record["image_id"], "137")
    service.execute(command)

    (request,) = captured
    [(label, data)] = image_payloads(request[-1]["content"])
    assert "<Picture 1>" in label and "原图.png" in label
    assert data == old.read_bytes()
    assert media.image_selection()["137"] == new_record["image_id"]
    project_images.resolve(old_record["relative_path"]).unlink()
    history = service.store.get(conversation["id"])["messages"]
    original_attachment = history[0]["image_groups"][0]["images"][0]
    assert ChatImages(workbench.output_dir).path(original_attachment).read_bytes() == data


@pytest.mark.parametrize("change", ["removed", "replaced"])
def test_unavailable_prepared_chat_image_is_not_silently_dropped(
    tmp_path: Path, offline: None, change: str,  # noqa: F811
) -> None:
    service = ConversationService(
        ProjectRepository(tmp_path / "project"),
        transport=lambda _: pytest.fail("the partially missing request reached the model"),
    )
    images = ChatImages(service.repository.output_dir)
    source = put_image(tmp_path / "参考.png", "red")
    record = images.import_file(source, label="本轮上传图 1")
    conversation = service.store.create()
    command = service.prepare(
        conversation["id"], "说说图片。",
        image_groups=[{"label": "本轮上传", "source": "upload", "images": [record]}],
    )
    path = images.path(record)
    if change == "removed":
        path.unlink()
    else:
        path.write_bytes(put_image(tmp_path / "替换.png", "blue").read_bytes())

    with pytest.raises(WorkspaceError, match="参考.png"):
        service.execute(command)


def test_shot_chat_discussion_uses_editor_snapshot_without_enforcing_draft_output(
    ui: SimpleNamespace,  # noqa: F811
) -> None:
    workbench, chat = ui.workbench, ui.workbench.chat
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    original = "镜头环绕人物，水面有红色反光。"
    workbench.specs.media.prompt.setPlainText(original)
    chat.input.setPlainText("右边这段如果改成推进，会有什么效果？先聊聊。")
    preview, attached = chat.request_preview()
    assert attached
    assert original in preview.request[-1]["content"]
    assert "仅输出完整、可直接复制的正文" not in preview.request[0]["content"]
    assert {"list_project_images", "show_shot_images"} <= {
        tool["function"]["name"] for tool in preview.tools
    }


def test_shot_chat_empty_editor_requests_the_missing_draft(
    ui: SimpleNamespace,  # noqa: F811
) -> None:
    workbench, chat = ui.workbench, ui.workbench.chat
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    workbench.specs.media.prompt.setPlainText("")
    chat.input.setPlainText("把右侧空着那份只改运镜成推进。")
    preview, attached = chat.request_preview()
    assert attached
    system = preview.request[0]["content"]
    assert "## 视频提示词（输入框里的当前内容）\n（空）" in preview.request[-1]["content"]
    assert "本镜的分镜" not in preview.request[-1]["content"]
    assert any("空" in line and ("询问" in line or "请用户" in line) for line in system.splitlines())


@pytest.mark.parametrize("slots", [("first_frame",), ("first_frame", "last_frame")])
def test_chat_candidates_arrive_before_reply_and_apply_only_after_confirmation(
    ui: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    slots: tuple[str, ...],
) -> None:
    workbench = ui.workbench
    chat = workbench.chat
    media = workbench.specs.media
    config = MediaConfig(selected_workflow_id="minimax-first-last")
    config.save(workbench.output_dir)
    workbench.navigate("video_prompts")
    workbench.specs.tabs.setCurrentIndex(3)
    search = ProjectImageSearch(workbench.output_dir)
    names = {"first_frame": "巷口远景", "last_frame": "人物回头"}
    assets = {}
    for role, color in zip(slots, ("red", "blue")):
        path = put_image(Path(workbench.output_dir) / f"{names[role]}.png", color)
        assets[role] = search.media.import_image(path)["image_id"]
    alternate = put_image(Path(workbench.output_dir) / "巷口远景_备选.png", "green")
    alternate_id = search.media.import_image(alternate)["image_id"]
    search.sync("hosted-llm", token=CancelToken())
    release = threading.Event()

    def call(call_id: str, name: str, arguments: JsonObject) -> JsonObject:
        return {
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(arguments, ensure_ascii=False),
            },
        }

    def complete(
        self: ScriptLLM,
        messages: list[JsonObject],
        *,
        tools: list[JsonObject] | None = None,
        trace_prompt: ModelRequest | None = None,
    ) -> JsonObject:
        assert tools
        outputs = [json.loads(item["content"]) for item in messages if item["role"] == "tool"]
        if not outputs:
            calls = [
                call(role, "find_project_images", {"slot": role, "query": names[role]})
                for role in slots
            ]
        elif len(outputs) == len(slots):
            assert release.wait(8)
            calls = [
                call(
                    "bind",
                    "set_shot_frames",
                    {result["slot"]: result["candidates"][0]["image_id"] for result in outputs},
                )
            ]
        else:
            assert outputs[-1]["status"] == "awaiting_confirmation"
            return {"role": "assistant", "content": "请核对图片后应用。"}
        return {"role": "assistant", "content": None, "tool_calls": calls}

    monkeypatch.setattr(ScriptLLM, "_completion", complete)
    target = media.frame_target()
    assert target
    original = media.image_selection()
    chat.input.setPlainText("帮我添加图片到首尾帧")
    chat.send()
    try:
        wait_until(
            lambda: any(
                isinstance(item, FrameSearchCard) and item.plain == "查图结果"
                for item in chat.messages.items
            )
        )
        assert workbench.tasks.busy("text")
        assert media.image_selection() == original
    finally:
        release.set()
        wait_until(lambda: not workbench.tasks.busy("text"))
    wait_until(lambda: bool(chat.frame_cards))
    card = next(iter(chat.frame_cards.values()))
    assert card.apply_button.isEnabled()
    alternate_button = next(
        button for button in card.findChildren(QToolButton) if "备选" in button.accessibleName()
    )
    assert not alternate_button.icon().isNull()

    write = media.write_draft

    def fail_write(*args: object, **kwargs: object) -> None:
        raise OSError("mock disk error")

    monkeypatch.setattr(media, "write_draft", fail_write)
    card.apply_button.click()
    assert media.image_selection() == original
    assert card.error.text() == "mock disk error"
    monkeypatch.setattr(media, "write_draft", write)

    for role in slots:
        node = target["slots"][role]["node"]
        media.image_fields[node].image_id = "different"
        with pytest.raises(WorkspaceError, match="已被修改"):
            media.set_shot_frames(target, assets)
        media.image_fields[node].image_id = original[node]
    alternate_button.click()
    assets["first_frame"] = alternate_id
    card.apply_button.click()
    assert (
        chat.service().store.get(chat.conversation_id)["messages"][-1]["frame_card"]["state"]
        == "applied"
    )
    saved = load_shot_drafts(workbench.output_dir)[target["shot_id"]][target["workflow_id"]][
        "images"
    ]
    assert saved == media.image_selection()
    assert all(saved[target["slots"][role]["node"]] == assets[role] for role in slots)
    chat.refresh()
    assert next(iter(chat.frame_cards.values())).plain == "首尾帧已应用"
