"""The app window keeps independent novel, short video and image workspaces.

Switching between them, closing the window, and running or stopping a task in each one.
Settings of the short video stay in a temp file; its project is a new one under tmp_path.
"""

import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QElapsedTimer, QSettings
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.common.cancellation import CancelToken
from core.gui.main_window import MainWindow
from core.gui.pages.short_video import workbench as workbench_module
from core.short_video.v2.feedback import TaskContext


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    from core.common import api_providers as api
    from core.generation import direct_context
    from core.gui.pages.image_creation import workspace as image_module

    ini = str(tmp_path / "workbench.ini")
    QSettings(ini, QSettings.IniFormat).setValue("last_project", str(tmp_path / "video"))
    for module in (workbench_module, image_module):
        monkeypatch.setattr(module, "QSettings", lambda *_: QSettings(ini, QSettings.IniFormat))
    # Offscreen, a question box would wait forever; tests that expect one replace this.
    monkeypatch.setattr(QMessageBox, "question", lambda *_: pytest.fail("unexpected question box"))
    monkeypatch.setattr(api, "get_config", lambda provider: api.APIConfig(
        provider, "https://example.invalid/v1", "writer", "test", "chat"))
    monkeypatch.setattr(direct_context, "direct_generate",
                        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("test fallback")))
    window = MainWindow()
    assert novel(window).new_project(tmp_path / "novel")
    yield window
    for feature in window.features.values():
        feature.cancel_all()
    wait_for(app, lambda: not busy(window))
    window.deleteLater()
    app.processEvents()


def novel(window):
    return window.novel


def video(window):
    return window.video


def busy(window):
    return any(feature.busy for feature in window.features.values())


def wait_for(app, predicate):
    timer = QElapsedTimer()
    timer.start()
    while not predicate() and timer.elapsed() < 10000:
        app.processEvents()
        QTest.qWait(5)
    assert predicate(), "did not reach the expected state"
    app.processEvents()


class NovelWork:
    """Hold one real novel page's task until released or cancelled."""

    def __init__(self, window, monkeypatch):
        from core.generation import text_model

        self.entered, self.release = threading.Event(), threading.Event()
        monkeypatch.setattr(text_model, "complete", self)
        workspace = novel(window)
        workspace.parameters_page.idea_edit.setPlainText("渡口的最后一班船")
        assert workspace.save()
        workspace.rail.rows["world"].click()
        workspace.generate_button.click()

    def __call__(self, config, messages, token, *, progress):
        from core.generation.novel import RequestRecord, Usage
        from core.generation.text_model import Reply

        progress("正在请求模型")
        self.entered.set()
        while not self.release.wait(0.03):
            token.raise_if_cancelled()
        return Reply("渡口", RequestRecord(messages, config.provider, config.model, "", Usage(), "stop"))


class VideoWork:
    def __init__(self):
        self.command = None
        self.token = CancelToken()
        self.task_context = TaskContext("文字", target="镜头1")
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self, report):
        self.entered.set()
        assert self.release.wait(8)
        self.token.raise_if_cancelled()
        return {"status": "succeeded"}


def test_novel_task_runs_and_stops_from_the_status_bar(app, window, monkeypatch):
    work = NovelWork(window, monkeypatch)
    assert window.status._state._text.text() == "世界设定 · 正在发送请求"
    wait_for(app, work.entered.is_set)
    assert novel(window).busy
    assert window.status._state._text.text() == "世界设定 · 正在请求模型"
    assert not novel(window).rail.config_button.isEnabled()
    window.status._stop.click()
    wait_for(app, lambda: not novel(window).busy)
    assert window.status._state._text.text() == "已停止等待"
    assert novel(window).rail.config_button.isEnabled()
    assert not novel(window).pages["world"].editor.toPlainText()


def test_switching_features_keeps_independent_running_tasks(app, window, monkeypatch):
    assert novel(window).stack.currentWidget() is novel(window).parameters_page
    novel(window).rail.rows["characters"].click()
    window.navigation.setCurrentIndex(1)
    workspace = video(window)
    assert workspace is not None and window.stack.currentWidget() is workspace
    assert novel(window).rail.isHidden()
    workspace.navigation["video_storyboard"].click()
    window.open_feature("novel")
    assert window.stack.currentWidget() is novel(window)
    assert novel(window).stack.currentWidget() is novel(window).pages["characters"]
    assert not novel(window).rail.isHidden()
    window.open_feature("video")
    assert workspace.right.currentWidget() is workspace.storyboard

    work = VideoWork()
    workspace.submit(work)
    wait_for(app, work.entered.is_set)
    window.open_feature("novel")
    assert window.stack.currentWidget() is novel(window) and workspace.busy
    assert window.status._stop.isHidden()
    novel_work = NovelWork(window, monkeypatch)
    wait_for(app, novel_work.entered.is_set)
    assert workspace.busy and novel(window).busy
    window.navigation.setCurrentIndex(1)
    assert window.stack.currentWidget() is workspace and window.navigation.currentIndex() == 1
    assert window.status.selected_task() == "text" and not window.status._stop.isHidden()
    novel_work.release.set()
    wait_for(app, lambda: not novel(window).busy)
    assert window.status.selected_task() == "text" and not window.status._stop.isHidden()
    assert novel(window).book.texts["world"] == "渡口"
    work.release.set()
    wait_for(app, lambda: not workspace.busy)
    window.open_feature("novel")
    assert "世界设定已生成" in window.status._state._text.text()


def test_discussion_can_run_with_writing_and_stop_independently(app, window, monkeypatch):
    writing = NovelWork(window, monkeypatch)
    wait_for(app, writing.entered.is_set)
    w = novel(window)
    panel = w.revision_panel
    entered = threading.Event()

    async def chat(config, messages, token, tools):
        entered.set()
        assert token.event.wait(8)
        token.raise_if_cancelled()

    from core.generation import text_model

    monkeypatch.setattr(text_model, "request_chat", chat)
    assert not panel.input.isReadOnly() and panel.new_button.isEnabled()
    panel.input.setPlainText("这条规则可信吗？")
    panel.send.click()
    wait_for(app, entered.is_set)
    assert w.runner.busy and w.chat_runner.busy
    assert w.status.selected_task() == "writing" and "正在请求模型" in w.status._state._text.text()
    assert "正在思考" in panel.progress.text() and "思考" not in w.status.context()
    assert w.save() and not w.dirty and not w.status._stop.isHidden()
    w.status.tasks.setCurrentIndex(w.status.tasks.findData("chat"))
    window.open_feature("video")
    assert window.current is window.video and window.status._stop.isHidden()
    window.open_feature("novel")
    assert window.status.selected_task() == "chat"
    window.status._stop.click()
    wait_for(app, lambda: not w.chat_runner.busy)
    assert w.runner.busy and w.status.selected_task() == "writing"
    assert "正在请求模型" in w.status._state._text.text() and not panel.progress.text()
    assert panel.session.draft == ""
    assert panel.session.messages[-2].content == "这条规则可信吗？"
    assert "已停止等待" in panel.session.messages[-1].content
    assert not panel.send.isEnabled()
    assert not w.status._stop.isHidden() and w.status._stop.isEnabled()
    writing.release.set()
    wait_for(app, lambda: not w.busy)
    assert w.dirty and w.book.texts["world"] == "渡口"


def test_background_novel_completion_requires_save_on_exit(app, window, monkeypatch):
    work = NovelWork(window, monkeypatch)
    wait_for(app, work.entered.is_set)
    window.open_feature("video")
    assert window.current is window.video
    work.release.set()
    wait_for(app, lambda: not window.novel.busy)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Cancel)
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and window.novel.dirty
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Save)
    event = QCloseEvent()
    window.closeEvent(event)
    assert event.isAccepted() and not window.novel.dirty


def test_discussion_first_then_generate_both_finish_on_image_page(app, window, monkeypatch):
    from types import SimpleNamespace

    from core.generation import text_model
    from core.generation.novel import RequestRecord, Usage
    from core.generation.text_model import Reply
    from core.short_video.v2 import conversation

    w = window.novel
    w.parameters_page.idea_edit.setPlainText("渡口")
    assert w.save()
    entered = {key: threading.Event() for key in ("chat", "writing")}
    release = {key: threading.Event() for key in entered}

    def respond(config, messages, token, *, progress):
        progress("正在请求模型")
        entered["writing"].set()
        assert release["writing"].wait(8)
        token.raise_if_cancelled()
        return Reply("生成的世界设定",
                     RequestRecord(messages, config.provider, config.model, "", Usage(2, 3), "stop"))

    async def chat(config, messages, token, tools):
        assert "聊聊渡口" in messages[-1]["content"]
        entered["chat"].set()
        assert release["chat"].wait(8)
        token.raise_if_cancelled()
        return SimpleNamespace(model=config.model, usage=SimpleNamespace(total_tokens=5), choices=[
            SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="讨论用的回答")),
        ])

    monkeypatch.setattr(text_model, "complete", respond)
    monkeypatch.setattr(text_model, "request_chat", chat)
    panel = w.revision_panel
    panel.input.setPlainText("聊聊渡口")
    panel.send.click()
    wait_for(app, entered["chat"].is_set)
    w.rail.rows["world"].click()
    assert w.generate_button.isEnabled()
    w.generate_button.click()
    wait_for(app, entered["writing"].is_set)
    window.open_feature("video")
    monkeypatch.setattr(conversation, "capture_model_snapshot",
                        lambda _: {"provider": "hosted-llm", "model": "offline"})
    monkeypatch.setattr(conversation, "validate_model_snapshot", lambda _: None)
    video_calls = []
    window.video.transport = lambda messages: video_calls.append(messages) or "短视频的回答"
    video_chat = window.video.chat
    assert video_chat.send_button.isEnabled() and not video_chat.input.toPlainText()
    video_chat.input.setPlainText("如何安排镜头？")
    video_chat.send_button.click()
    wait_for(app, lambda: not window.video.busy)
    assert len(video_calls) == 1 and "聊聊渡口" not in str(video_calls)
    saved = video_chat.service().store.get(video_chat.conversation_id)
    assert [m["content"] for m in saved["messages"]] == ["如何安排镜头？", "短视频的回答"]
    assert w.runner.busy and w.chat_runner.busy
    window.open_feature("image")
    assert window.current is window.image and w.busy
    image_status = window.status
    image_context = image_status.context()
    release["writing"].set()
    wait_for(app, lambda: not w.runner.busy)
    assert w.status.selected_task() == "chat" and w.chat_runner.busy
    release["chat"].set()
    wait_for(app, lambda: not w.busy)
    assert window.status is image_status and image_status.context() == image_context
    assert w.book.texts["world"] == "生成的世界设定"
    assert w.status._state._text.text() == "世界设定已生成 · 未保存"
    assert w.book.requests["world"].usage.actual == 5 and w.book.last_discussion.rounds[0].usage.actual == 5
    assert [m.content for m in panel.session.messages] == ["聊聊渡口", "讨论用的回答"]
    assert w.book.total_tokens == 10 and w.dirty
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Cancel)
    assert not window.close()
    window.open_feature("novel")
    assert window.current is w and w.save()


def test_closing_asks_while_a_task_runs_and_stops_it(app, window, monkeypatch):
    work = NovelWork(window, monkeypatch)
    wait_for(app, work.entered.is_set)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    kept = QCloseEvent()
    window.closeEvent(kept)
    assert not kept.isAccepted() and novel(window).busy
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    closed = QCloseEvent()
    window.closeEvent(closed)
    assert closed.isAccepted()
    wait_for(app, lambda: not novel(window).busy)
    assert window.status._state._text.text() == "已停止等待"


class ChooseService:
    """Stands in for the model-service dialog: the person picks ``provider`` and saves."""

    provider = "qwen"
    opened_with = []

    def __init__(self, provider, _parent, *, disable_transitions: bool = False):
        self.opened_with.append(provider)

    def exec(self):
        return QDialog.DialogCode.Accepted

    def selected_provider(self):
        return self.provider

    def deleteLater(self):
        pass


def test_each_feature_keeps_its_own_model_service(app, window, monkeypatch):
    from core.gui.pages.novel import workspace as novel_workspace

    monkeypatch.setattr(workbench_module, "ModelConfigDialog", ChooseService)
    monkeypatch.setattr(novel_workspace, "ModelConfigDialog", ChooseService)
    ChooseService.opened_with = []
    # The novel work in use was saved with DeepSeek.
    combo = novel(window).rail.model_combo
    combo.setCurrentIndex(combo.findData("deepseek"))
    assert novel(window).save()
    window.open_feature("video")
    workspace = video(window)
    assert workspace.model() == "deepseek"

    # 服务配置 → 生成模型配置 in the short video picks 千问 for the short video only.
    novel_status = []
    monkeypatch.setattr(novel(window), "model_settings_changed", lambda: novel_status.append(1))
    ChooseService.provider = "qwen"
    workspace.configure_text_model()
    assert ChooseService.opened_with == ["deepseek"]
    assert workspace.model() == "qwen" and workspace.model_config_button.text().endswith("千问官方")
    assert novel(window).selected_model() == "deepseek"
    assert novel_status == [1], "saved addresses and keys are shown again in the novel too"

    # The novel changing its service leaves the short video's alone, also after reopening.
    window.open_feature("novel")
    video_status = []
    monkeypatch.setattr(workspace, "model_settings_changed", lambda: video_status.append(1))
    ChooseService.provider = "hosted-llm"
    novel(window)._configure_model()
    assert novel(window).selected_model() == "hosted-llm"
    assert workspace.model() == "qwen" and video_status == [1]
    assert novel(window).save()
    reopened = workbench_module.Workbench(window, inherit_model="hosted-llm")
    assert reopened.model() == "qwen"
    reopened.deleteLater()
