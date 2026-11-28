"""Switching pages refreshes only what is shown, one read of the project serves a whole refresh,
and the chat stream is redrawn only when what it shows has changed."""

import os
import threading
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_shot_assets import scenario  # noqa: F401
from test_video_v2_repository import novel, project, prompt_project  # noqa: F401

from core.short_video.v2 import conversation
from core.short_video.v2.image_search import save_search_settings, search_settings
from core.short_video.v2.media_repository import MediaRepository
from core.short_video.v2.models import fingerprint
from core.short_video.v2.project_service import ProjectService
from core.short_video.v2.repository import ProjectRepository, shared_project_reads

PAGE_KEYS = ["video_source", "video_adaptation", "video_storyboard", "video_prompts"]


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(
        conversation,
        "capture_model_snapshot",
        lambda _: {"provider": "hosted-llm", "model": "offline"},
    )
    monkeypatch.setattr(conversation, "validate_model_snapshot", lambda _: None)


@pytest.fixture
def ui(scenario, tmp_path, monkeypatch, offline):  # noqa: F811
    """The real short-video workbench on a test project; settings stay in a temp file."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    from core.gui.pages.short_video import workbench as workbench_module

    app = QApplication.instance() or QApplication([])
    ini = str(tmp_path / "workbench.ini")
    settings = QSettings(ini, QSettings.IniFormat)
    settings.setValue("last_project", scenario.output_dir)
    settings.sync()
    monkeypatch.setattr(
        workbench_module, "QSettings", lambda *_: QSettings(ini, QSettings.IniFormat)
    )
    host = SimpleNamespace(status=Mock(), open_feature=Mock(), model_settings_saved=Mock())
    workbench = workbench_module.Workbench(host)
    workbench.resize(1400, 900)
    workbench.show()
    app.processEvents()
    yield SimpleNamespace(app=app, workbench=workbench, repository=scenario)
    workbench.close()
    workbench.deleteLater()
    app.processEvents()


def spy(monkeypatch, owner, name):
    calls = []
    original = getattr(owner, name)

    def wrapper(*args, **kwargs):
        calls.append(name)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, wrapper)
    return calls


def page_spies(monkeypatch, workbench):
    pages = {
        "video_source": workbench.source,
        "novel": workbench.novel,
        "video": workbench.video,
        "video_storyboard": workbench.storyboard,
        "video_prompts": workbench.specs,
        "chat": workbench.chat,
    }
    return {key: spy(monkeypatch, page, "refresh") for key, page in pages.items()}


def counted_reads(monkeypatch):
    reads = []
    original = ProjectRepository._read

    def counting(self):
        reads.append(self.path)
        return original(self)

    monkeypatch.setattr(ProjectRepository, "_read", counting)
    return reads


def test_new_project_saves_its_name_before_the_first_article(ui, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFileDialog, QLineEdit

    workbench = ui.workbench
    folder = tmp_path / "新目录"
    folder.mkdir()
    candidate = ProjectRepository(folder / "白猫短剧")
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(folder))
    monkeypatch.setattr(QDialog, "exec", lambda _: QDialog.Rejected)
    workbench.new_project()
    assert workbench.output_dir == ui.repository.output_dir
    assert not candidate.path.exists()

    def enter_name(dialog):
        name = dialog.findChild(QLineEdit)
        assert name.text() == "新项目"
        save = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Save)
        name.setText("   ")
        assert not save.isEnabled()
        name.setText("  白猫短剧  ")
        save.click()
        return dialog.result()

    monkeypatch.setattr(QDialog, "exec", enter_name)
    workbench.new_project()
    assert candidate.path.is_file()
    assert workbench.project_button.text() == "白猫短剧"
    assert not candidate.load()["current"]
    workbench.source.article.setPlainText("白猫走进小巷。")
    assert workbench.source.save()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: candidate.output_dir)
    workbench.browse_project()
    assert ProjectService(candidate).title() == workbench.project_button.text() == "白猫短剧"


def test_two_new_projects_in_one_parent_have_separate_image_libraries(ui, tmp_path, monkeypatch):
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QFileDialog

    workspace = ui.workbench
    parent = tmp_path / "projects"
    parent.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(parent))
    monkeypatch.setattr(workspace, "ask_project_title", lambda *_: "短剧")

    workspace.new_project()
    first = Path(workspace.output_dir)
    library = MediaRepository(first)
    assert library.resolve("images").is_dir()
    incoming = tmp_path / "素材"
    incoming.mkdir()
    path = tmp_path / "第一部.png"
    image = QImage(8, 8, QImage.Format_RGB32)
    image.fill(0x2266AA)
    assert image.save(str(path))
    saved = library.import_image(path)
    save_search_settings(library, str(incoming), False)

    workspace.new_project()
    second = Path(workspace.output_dir)
    second_library = MediaRepository(second)
    assert (first, second) == (parent / "短剧", parent / "短剧-2")
    assert ProjectRepository(first).load()["project_id"] != workspace.repository.load()["project_id"]
    assert second_library.resolve("images").is_dir()
    assert second_library.images() == []
    assert search_settings(second_library) == {"directory": "", "visual": False}

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(first))
    workspace.browse_project()
    assert Path(workspace.output_dir) == first
    assert MediaRepository(workspace.output_dir).images() == [saved]
    assert search_settings(MediaRepository(workspace.output_dir))["directory"] == str(incoming)


def test_rename_project_preserves_content_and_unsaved_edits(ui, monkeypatch):
    from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLineEdit, QPushButton

    workbench = ui.workbench
    before = ui.repository.load()
    previous_title = workbench.project_button.text()
    workbench.source.article.setPlainText("这段原文还没有保存。")

    def rename(dialog):
        if dialog.windowTitle() == "项目设置":
            button = next(b for b in dialog.findChildren(QPushButton) if b.text() == "重命名")
            button.click()
        else:
            name = dialog.findChild(QLineEdit)
            assert name.text() == previous_title
            name.setText("新的项目名")
            dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Save).click()
        return dialog.result()

    monkeypatch.setattr(QDialog, "exec", rename)
    workbench.project_settings()

    after = ui.repository.load()
    assert after["project_title"] == workbench.project_button.text() == "新的项目名"
    assert after["project_id"] == before["project_id"]
    assert after["current"] == before["current"] and after["records"] == before["records"]
    assert workbench.output_dir == ui.repository.output_dir
    assert workbench.source.dirty
    assert workbench.source.article.toPlainText() == "这段原文还没有保存。"


# -- only the shown page -------------------------------------------------------------------


def test_switching_refreshes_only_the_page_shown_and_leaves_the_chat_alone(ui, monkeypatch):
    workbench = ui.workbench
    workbench.adaptation.setCurrentIndex(0)
    calls = page_spies(monkeypatch, workbench)
    expected = {
        "video_source": "video_source",
        "video_adaptation": "novel",
        "video_storyboard": "video_storyboard",
        "video_prompts": "video_prompts",
    }
    for key in PAGE_KEYS:
        for value in calls.values():
            value.clear()
        assert workbench.navigate(key)
        ui.app.processEvents()
        refreshed = {name for name, value in calls.items() if value}
        assert refreshed == {expected[key]}, key


def test_a_hidden_page_catches_up_with_a_new_version_when_shown(ui, monkeypatch):
    workbench, repository = ui.workbench, ui.repository
    workbench.navigate("video_storyboard")
    old_id = workbench.storyboard.record["id"]
    workbench.navigate("video_source")
    board = repository.current("storyboard")
    content = deepcopy(board["content"])
    content["shots"][0]["action"] = "后台存入的新动作"
    saved = repository.save(
        "storyboard", content, board["dependency_refs"],
        expected_revision=repository.load()["revision"],
    )
    calls = page_spies(monkeypatch, workbench)
    workbench.refresh()  # After a save or a finished task: the shown page and the chat.
    assert calls["video_source"] and calls["chat"] and not calls["video_storyboard"]
    assert workbench.storyboard.record["id"] == old_id
    workbench.navigate("video_storyboard")
    assert workbench.storyboard.record["id"] == saved["id"]
    assert workbench.storyboard.editor.value()["shots"][0]["action"] == "后台存入的新动作"


def test_the_other_rewrite_tab_refreshes_when_it_is_shown(ui, monkeypatch):
    workbench = ui.workbench
    workbench.adaptation.setCurrentIndex(0)
    workbench.navigate("video_adaptation")
    calls = page_spies(monkeypatch, workbench)
    workbench.adaptation.setCurrentIndex(1)
    assert calls["video"] and not calls["novel"]
    workbench.navigate("video_source")
    calls["novel"].clear()
    workbench.adaptation.setCurrentIndex(0)  # Not on screen: waits until 改写 is shown.
    assert not calls["novel"]


def test_the_video_area_loads_only_on_the_shot_tab(ui, monkeypatch):
    workbench = ui.workbench
    media = workbench.specs.media
    workbench.specs.tabs.setCurrentIndex(0)  # 人物
    loads = spy(monkeypatch, media, "refresh")
    results = spy(monkeypatch, media, "refresh_result")
    workbench.navigate("video_prompts")
    workbench.refresh_task_controls()
    workbench.refresh()
    assert loads == [] and results == []
    workbench.specs.tabs.setCurrentIndex(3)  # 镜头
    assert loads and results
    results.clear()
    workbench.refresh_task_controls()
    assert results


# -- one read of the project per refresh -----------------------------------------------------


@pytest.mark.parametrize("key", PAGE_KEYS)
def test_one_switch_reads_the_project_file_once(ui, monkeypatch, key):
    workbench = ui.workbench
    workbench.specs.tabs.setCurrentIndex(3)  # The busiest page: 提示词 → 镜头.
    workbench.navigate("video_source" if key != "video_source" else "video_storyboard")
    reads = counted_reads(monkeypatch)
    workbench.navigate(key)
    assert len(reads) == 1
    reads.clear()
    workbench.refresh()
    assert len(reads) == 1


@pytest.mark.parametrize("key", PAGE_KEYS)
def test_a_refresh_leaves_the_shared_project_state_unchanged(ui, key):
    workbench = ui.workbench
    workbench.specs.tabs.setCurrentIndex(3)
    workbench.navigate(key)
    with shared_project_reads():
        shared = workbench.repository.load()
        before = fingerprint(shared)
        workbench.refresh()
        workbench.refresh_shown()
        assert workbench.repository.load() is shared
    assert fingerprint(shared) == before == fingerprint(workbench.repository.load())


def test_shared_reads_see_writes_and_stay_on_their_own_thread(project):  # noqa: F811
    assert project.load() is not project.load()
    with shared_project_reads():
        first = project.load()
        assert ProjectRepository(project.output_dir).load() is first
        other = []
        thread = threading.Thread(target=lambda: other.append(project.load()))
        thread.start()
        thread.join()
        assert other[0] is not first and other[0] == first
        saved = novel(project)  # A write in the same period.
        after = project.load()
        assert after is not first and after["revision"] == first["revision"] + 1
        assert after["current"]["novel_copy"] == saved["id"]
        assert project.load() is after
        # A write from another thread is noticed by the file's time and size.
        thread = threading.Thread(target=lambda: novel(ProjectRepository(project.output_dir)))
        thread.start()
        thread.join()
        assert project.load()["revision"] == after["revision"] + 1
    assert project.load() is not project.load()


def test_a_read_waits_while_another_thread_saves(project):  # noqa: F811
    """An open read makes Windows refuse the save's file swap, so reads wait for the save."""
    from core.common.locks import project_lock

    done = []
    with project_lock(str(project.root / ".v2-project.lock"), timeout=5):
        reader = threading.Thread(target=lambda: done.append(project.load()["revision"]))
        reader.start()
        reader.join(0.3)
        assert done == []
    reader.join()
    assert done == [project.load()["revision"]]


# -- chat is redrawn only when its content changes ---------------------------------------------


def talk(repository, conversation_id, text):
    service = conversation.ConversationService(repository, transport=lambda _: "只保留一个动作。")
    service.execute(service.prepare(conversation_id, text))


def test_chat_is_not_redrawn_when_nothing_it_shows_has_changed(ui):
    workbench, repository = ui.workbench, ui.repository
    chat = workbench.chat
    workbench.navigate("video_source")
    conversation_id = conversation.ConversationService(repository).store.create()["id"]
    talk(repository, conversation_id, "镜头太长了吗")
    chat.conversation_id = conversation_id
    chat.refresh()
    drawn = list(chat.messages.items)
    assert len(drawn) == 2
    chat.refresh()
    workbench.refresh()
    workbench.navigate("video_adaptation")
    workbench.navigate("video_prompts")
    assert all(a is b for a, b in zip(chat.messages.items, drawn, strict=True))
    # The storyboard page brings cards under replies: drawn again.
    workbench.navigate("video_storyboard")
    on_storyboard = list(chat.messages.items)
    assert on_storyboard[0] is not drawn[0]
    chat.refresh()
    assert all(a is b for a, b in zip(chat.messages.items, on_storyboard, strict=True))
    # A new message is drawn.
    talk(repository, conversation_id, "再短一点")
    chat.refresh()
    assert len(chat.messages.items) == 4 and chat.messages.items[0] is not on_storyboard[0]


# -- the refresh right after a send --------------------------------------------------------------


def test_the_refresh_after_a_send_reads_the_project_once_under_the_lock(ui, monkeypatch):
    """The task may already be saving: an open read makes Windows refuse the save's file swap."""
    from core.common.locks import project_lock
    from core.short_video.v2.conversation import ChatWork

    workbench, repository = ui.workbench, ui.repository
    workbench.specs.tabs.setCurrentIndex(3)  # The shot tab also refreshes the video status.
    workbench.navigate("video_prompts")
    conversation_id = conversation.ConversationService(repository).store.create()["id"]
    talk(repository, conversation_id, "镜头太长了吗")
    workbench.chat.conversation_id = conversation_id
    command = conversation.ConversationService(repository).prepare(conversation_id, "再短一点")
    lock = project_lock(str(workbench.repository.root / ".v2-project.lock"), timeout=5)
    held = []
    original = ProjectRepository._read

    def recording(self):
        held.append(lock.is_locked)
        return original(self)

    monkeypatch.setattr(ProjectRepository, "_read", recording)
    started = SimpleNamespace(signals=SimpleNamespace(progress=Mock()))
    monkeypatch.setattr(workbench.tasks.runners["text"], "run", lambda *_, **__: started)
    work = ChatWork(repository, command)
    workbench.submit(work)
    workbench.tasks.finish("text", work)
    assert held == [True]
