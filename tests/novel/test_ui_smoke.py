"""通过真实 Qt 控件、任务通道和 OpenAI SDK 验收单阶段工作区，网络使用内存服务。"""
import json
import os
import threading
from dataclasses import asdict
from types import SimpleNamespace

import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from openai import AsyncOpenAI
from PySide6.QtCore import QElapsedTimer, QEventLoop, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel, QMessageBox, QPushButton, QToolTip

from core.common import api_providers as api
from core.generation import direct_context, discussion, novel_store, text_model
from core.generation.discussion_tools import tool_specs
from core.generation.novel import MATERIALS, STAGES, DiscussionSource, DiscussionTurn, Message
from core.generation.novel_store import FILENAME, ProjectFile
from core.generation.writing import display_messages
from core.gui import theme
from core.gui.main_window import MainWindow
from core.gui.pages.novel.content_page import MaterialPreview, PromptDialog


def wait(workspace):
    for runner in (workspace.runner, workspace.chat_runner):
        if not runner.busy:
            continue
        loop = QEventLoop()
        runner.task_finished.connect(loop.quit)
        QTimer.singleShot(15000, loop, loop.quit)
        loop.exec()
    QApplication.processEvents()
    assert not workspace.busy


def wait_until(predicate):
    timer = QElapsedTimer()
    timer.start()
    while not predicate() and timer.elapsed() < 4000:
        QTest.qWait(5)
    assert predicate()


@pytest.fixture
def server(monkeypatch):
    calls = []

    def reply(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": str(len(calls)), "created": 1, "model": "writer-v2", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": f"第 {len(calls)} 次回应\n\n第二段 🍃\n",
            }}],
            "usage": {"prompt_tokens": 13, "completion_tokens": 7, "total_tokens": 20},
        })

    def factory(**kwargs):
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(reply)))

    monkeypatch.setattr(api, "get_config", lambda provider: api.APIConfig(
        provider, "https://example.invalid/v1", "writer", "test-only-key", "chat"))
    monkeypatch.setattr(api, "AsyncOpenAI", factory)
    return calls


@pytest.fixture
def workspace(tmp_path, monkeypatch, server):
    app = QApplication.instance() or QApplication([])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(direct_context, "direct_generate",
                        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("test fallback")))
    monkeypatch.setattr(QMessageBox, "question", lambda *_: pytest.fail("unexpected question"))
    app.setStyleSheet(theme.build_qss())
    window = MainWindow()
    window.resize(1200, 760)
    window.show()
    app.processEvents()
    yield window.novel
    window.novel.cancel_all()
    wait(window.novel)
    window.hide()
    window.deleteLater()
    app.processEvents()


def preview(button):
    seen = []

    def read():
        modal = QApplication.activeModalWidget()
        if isinstance(modal, PromptDialog):
            seen.append(modal.viewer.toPlainText())
            seen.append(modal.viewer.isReadOnly())
            seen.extend(label.text() for label in modal.findChildren(QLabel))
            modal.reject()

    QTimer.singleShot(0, read)
    button.click()
    assert seen and seen[1] is True
    return seen[0], " ".join(seen[2:])


def begin(workspace, root):
    assert workspace.new_project(root)
    workspace.parameters_page.idea_edit.setPlainText("最后一班渡船。\n窗外有人要退票。")
    workspace.parameters_page.title_edit.setText("渡口")
    workspace.parameters_page.combos["genre"].setEditText("悬疑推理")
    assert workspace.save()


def test_default_parameters_and_unrestricted_navigation(workspace, server, tmp_path):
    w = workspace
    assert w.stage == "parameters" and not w.dirty
    assert w.stack.count() == len(w.rail.rows) == 6
    assert list(w.rail.rows) == list(STAGES)
    assert w.rail.rows["parameters"].isChecked()
    assert w.parameters_page.values()["story_length"] == "短篇小说"
    assert w.parameters_page.values()["tone"] == "自然流畅"
    assert not w.generate_button.isVisible() and not w.preview_button.isVisible()
    assert not list(tmp_path.iterdir())
    panel = w.revision_panel
    panel.input.setPlainText("我打算改写结尾")
    for key in reversed(STAGES):
        row = w.rail.rows[key]
        assert row.isEnabled() and row.isVisible()
        QTest.mouseClick(row, Qt.LeftButton)
        assert w.stage == key and row.isChecked()
        assert w.stack.currentWidget() is w.pages.get(key, w.parameters_page)
        assert panel.isVisible() and panel.input.toPlainText() == "我打算改写结尾"
    controls = [x.text() for cls in (QPushButton, QLabel) for x in w.window().findChildren(cls)]
    for removed in ("待复审", "重新生成", "质量闭环", "工作流总览", "运行完整流程",
                    "未开始", "部分完成", "已完成", "阶段详情", "分步生成", "应用所选"):
        assert not any(removed in label for label in controls)
    assert not server


def test_prose_style_edit_restore_save_and_preview(workspace, tmp_path, server):
    from core.generation.novel import DEFAULT_PROSE_STYLE

    w = workspace
    root = tmp_path / "正文文风"
    begin(w, root)
    page = w.parameters_page
    assert page.style_edit.toPlainText() == DEFAULT_PROSE_STYLE
    assert not page.reset_style_button.isEnabled() and not w.dirty
    for stage in MATERIALS:
        w._set_material(stage, "已保存的" + STAGES[stage])
    assert w.save()
    custom = "像老船工口述。\n只写他亲眼看到的细节。"
    page.style_edit.setPlainText(custom)
    assert w.dirty and w.book.prose_style == custom
    page.reset_style_button.click()
    assert w.book.prose_style == DEFAULT_PROSE_STYLE
    page.style_edit.undo()
    assert w.book.prose_style == custom
    w._navigate("world")
    assert custom not in display_messages(w._writing_messages())
    w._navigate("chapters")
    w.generate_button.click()
    assert not server and "正文文笔风格已修改" in w.problem.text()
    assert w.save() and w.open_project(root)
    assert page.style_edit.toPlainText() == custom
    w._navigate("chapters")
    before, _ = preview(w.preview_button)
    assert custom in before
    w.generate_button.click()
    wait(w)
    assert len(server) == 1 and custom in server[0]["messages"][1]["content"]
    assert w.save()
    original = w.book.chapters[1]
    w._navigate("parameters")
    page.style_edit.clear()
    assert w.save() and w.open_project(root)
    assert not page.style_edit.toPlainText() and w.book.chapters[1] == original
    w._navigate("chapters")
    assert preview(w.preview_button)[0] == before
    w.chapter_page.chapter.setValue(2)
    assert "正文文笔风格" not in preview(w.preview_button)[0]
    assert w.new_project(tmp_path / "新书")
    assert page.style_edit.toPlainText() == DEFAULT_PROSE_STYLE


def test_toggle_prose_style_preserves_text_and_disables_both_inputs(workspace, tmp_path, server):
    w = workspace
    root = tmp_path / "文风开关"
    begin(w, root)
    page = w.parameters_page
    panel = w.revision_panel
    custom = "保留自定义的文风。\n少用套话。"
    page.style_edit.setPlainText(custom)
    for stage in MATERIALS:
        w._set_material(stage, STAGES[stage])
    assert page.style_enabled.isChecked() and w.save()
    panel.allow_tools.setChecked(True)
    page.style_enabled.click()
    assert w.dirty and not page.style_edit.isEnabled() and not page.reset_style_button.isEnabled()
    assert page.style_edit.toPlainText() == custom
    assert "prose_style" not in preview(panel.preview)[0]
    w._navigate("chapters")
    w.generate_button.click()
    assert not server and "请先保存" in w.problem.text()
    assert w.save() and w.open_project(root)
    assert not page.style_enabled.isChecked() and page.style_edit.toPlainText() == custom
    w._navigate("chapters")
    assert "正文文笔风格" not in preview(w.preview_button)[0]
    w.generate_button.click()
    wait(w)
    assert custom not in server[0]["messages"][1]["content"]
    w._navigate("parameters")
    page.style_enabled.click()
    assert page.style_edit.isEnabled() and page.reset_style_button.isEnabled()
    assert page.style_edit.toPlainText() == custom
    assert w.save() and w.open_project(root)
    assert page.style_enabled.isChecked()
    w._navigate("chapters")
    w.chapter_page.chapter.setValue(2)
    assert custom in preview(w.preview_button)[0]


def test_quote_style_passes_only_selection_and_keeps_its_source(workspace, tmp_path, server):
    w = workspace
    root = tmp_path / "引用文风"
    begin(w, root)
    style = w.parameters_page.style_edit
    style.setPlainText("保密的首行\n对白保留乡音，隐藏同一行的其余内容。\n保密的末行")
    style.setFocus()
    style.setTextCursor(style.document().find("对白保留乡音"))
    panel = w.revision_panel
    panel.quote_button.click()
    assert panel.session.quote_source == DiscussionSource("prose_style", None, 2, 2, True)
    w.rail.rows["chapters"].click()
    panel.input.setPlainText("这条要求清楚吗？")
    panel.send.click()
    wait(w)
    text = server[0]["messages"][-1]["content"]
    assert "对白保留乡音" in text and "正文文笔风格 · 第 2 行（未保存）" in text
    assert "保密的" not in text and "隐藏同一行" not in text
    assert w.save() and w.open_project(root)
    panel.input.setPlainText("请逐字贴出上轮选段。")
    assert w._discussion_context().historical_quote.text == "对白保留乡音"


def test_chapter_navigation_and_creation(workspace):
    w = workspace
    w._navigate("chapters")
    nav = w.chapter_page.chapter
    assert not nav.previous.isEnabled() and not nav.next.isEnabled()
    nav.create.click()
    assert nav.value() == 2 and w.dirty
    nav.previous.click()
    assert nav.value() == 1 and nav.total.text() == "共 2 章"
    w.chapter_page.editor.setPlainText("第一章 没人开门\n第一章草稿")
    assert nav.selector.currentText() == "第 1 章  没人开门"
    nav.next.click()
    assert nav.value() == 2 and not w.chapter_page.editor.toPlainText()
    w.chapter_page.editor.setPlainText("第二章草稿")
    nav.previous.click()
    assert w.chapter_page.editor.toPlainText() == "第一章 没人开门\n第一章草稿"
    w._set_material("scenes", "# 第 5 章  渡口")
    nav.create.click()
    assert nav.value() == 6 and not nav.next.isEnabled()
    nav.previous.click()
    assert nav.selector.currentText() == "第 5 章  渡口"
    nav.previous.click()
    assert nav.value() == 2 and w.chapter_page.editor.toPlainText() == "第二章草稿"
    nav.selector.activated.emit(0)
    assert nav.value() == 1 and not nav.previous.isEnabled()


def test_chapter_catalog_shows_total_titles_and_switches(workspace):
    w = workspace
    w.book.texts["scenes"] = "# 第 1 章  雾中的渡口\n场景一\n\n## 第 3 章：最后的船票\n场景二"
    w.book.chapters[2] = "已经写好的正文"
    w._refresh_chapter_catalog()
    page = w.chapter_page
    assert page.chapter.total.text() == "共 3 章"
    assert [(number, title, body) for number, (title, body) in page.chapter.catalog] == [
        (1, "雾中的渡口", False), (2, "", True), (3, "最后的船票", False),
    ]
    menu = page.chapter._chapter_menu()
    assert [action.text() for action in menu.actions()] == [
        "第 1 章  雾中的渡口", "第 2 章  ✓", "第 3 章  最后的船票",
    ]
    menu.actions()[1].trigger()
    assert page.chapter.value() == 2 and page.editor.toPlainText() == "已经写好的正文"


def test_six_stages_preview_saved_inputs_and_two_chapters(workspace, server, monkeypatch, tmp_path):
    w = workspace
    root = tmp_path / "作品"
    root.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(root))
    w.rail.new_button.click()
    assert w.project.root == root.resolve()
    assert not server
    w.parameters_page.idea_edit.setPlainText("末班渡船\n女儿找父亲退票。")
    w.parameters_page.combos["theme"].setEditText("告别")
    w.parameters_page.combos["genre"].setEditText("爱情")
    assert w.parameters_page.combos["theme"].currentText() == "告别"
    w.save_button.click()
    assert not server and not w.dirty
    previous = []
    progress = []
    w.runner.progress.connect(lambda *_: progress.append(w.status._state._text.text()))
    chapters = w.chapter_page.chapter
    for number, key in enumerate([*MATERIALS, "chapters", "chapters"], start=1):
        w.rail.rows[key].click()
        if number == 6:
            chapters.setValue(2)
        editor = w.pages[key].editor
        assert editor.toPlainText() == "" and w.generate_button.isEnabled()
        before, model = preview(w.preview_button)
        assert "待发送" in model and "writer" in model
        assert len(server) == number - 1
        assert "末班渡船\n女儿找父亲退票。" in before
        assert all(entry in before for entry in previous)
        label = STAGES[key] if key in MATERIALS else f"第 {chapters.value()} 章"
        w.generate_button.click()
        assert w.status._state._text.text() == label + " · 正在发送请求"
        w.generate_button.click()
        wait(w)
        assert progress[-1] == label + " · 正在请求模型"
        assert w.status._state._text.text() == label + "已生成 · 未保存"
        assert w.stage == key and not w.generate_button.isEnabled()
        text = f"第 {number} 次回应\n\n第二段 🍃\n"
        assert len(server) == number
        if key in MATERIALS:
            assert w.book.texts[key] == text and editor.isReadOnly()
        else:
            assert editor.toPlainText() == text
        assert w.dirty and w.save_button.isEnabled()
        assert w.discussion_meter.usage.text() == f"作品累计 {number * 20} Token"
        assert "test-only-key" not in (root / FILENAME).read_text(encoding="utf-8")
        assert all(msg["content"] in before for msg in server[-1]["messages"])
        assert [msg["role"] for msg in server[-1]["messages"]] == ["system", "user"]
        assert w.project.root.name in w.status._context.text()
        record = w.book.requests[w.book.last_request]
        assert display_messages(record.messages) == before
        assert all(previous_item in server[-1]["messages"][1]["content"] for previous_item in previous)
        assert w.saved.requests.get(w.book.last_request) is None
        if number == 6:
            assert "只写第 2 章" in before and chapters.value() == 2
        if key == "chapters":
            text = f"作者第 {number} 处改动\n\n  保留空白\n"
            editor.setPlainText(text)
        previous.append(text)
        w.save_button.click()
        assert not w.dirty and w.stage == key
        assert w.status._state._text.text() == "作品已保存"
        actual, model = preview(w.preview_button)
        assert "已发送" in model and "writer-v2" in model
        assert actual == before and len(server) == number
    assert set(p.name for p in root.iterdir()) <= {FILENAME, ".novelwriter.lock"}
    w.rail.open_button.click()
    assert w.stage == "parameters" and not w.dirty
    w.rail.rows["chapters"].click()
    assert w.chapter_page.editor.toPlainText() == previous[4]
    chapters.setValue(2)
    assert w.chapter_page.editor.toPlainText() == previous[5]
    assert w.book.total_tokens == 120 and not w.dirty
    w.rail.rows["world"].click()
    w._set_material("world", "新规则：只收纸票。")
    w.save_button.click()
    assert "可能受影响" in w.status._context.text()
    assert "人物设计" in w.status._context.text() and "正文创作" in w.status._context.text()
    assert w.book.chapters == {1: previous[4], 2: previous[5]}
    assert len(server) == 6


def test_missing_or_unsaved_input_only_affects_generation(workspace, server, tmp_path):
    w = workspace
    begin(w, tmp_path / "作者目录")
    w.rail.rows["structure"].click()
    w.generate_button.click()
    assert "未发送请求" in w.status._state._text.text() and "人物设计" in w.status.context()
    assert "世界设定" in w.problem.text() and "人物设计" in w.problem.text()
    assert not server and w.stage == "structure"
    w._set_material("world", "新规则")
    w.generate_button.click()
    assert "已修改" in w.problem.text() and not server
    for stage in MATERIALS:
        w._set_material(stage, f"手写{stage}")
    w.rail.rows["chapters"].click()
    w.chapter_page.chapter.setValue(2)
    w.save_button.click()
    w.generate_button.click()
    assert "第 1 章" in w.problem.text()
    w.chapter_page.chapter.setValue(1)
    w.chapter_page.editor.setPlainText("第一章原文")
    w.chapter_page.chapter.setValue(2)
    w.generate_button.click()
    assert not server and "先保存" in w.problem.text()
    assert w.book.chapters[1] == "第一章原文"
    w.save_button.click()
    w.generate_button.click()
    wait(w)
    assert "第一章原文" in server[0]["messages"][1]["content"]
    w.chapter_page.chapter.setValue(1)
    w.chapter_page.editor.setPlainText("修改第一章内容")
    w.save_button.click()
    assert "后续章节" in w.status._context.text()
    assert w.book.chapters[2].startswith("第 1 次回应")
    assert len(server) == 1


def test_status_click_shows_one_summary_without_request_details(workspace, server, tmp_path, monkeypatch):
    w = workspace
    begin(w, tmp_path / "简要状态")
    bar = w.status
    summaries = []
    monkeypatch.setattr(QToolTip, "showText", lambda _, text, *args: summaries.append(text))
    w.rail.rows["world"].click()
    w.generate_button.click()
    QTest.mouseClick(bar._state._text, Qt.LeftButton)
    assert summaries == ["世界设定 · 正在发送请求"]
    wait(w)
    QTest.mouseClick(bar._context, Qt.LeftButton)
    assert summaries[-1] == "世界设定已生成 · 未保存"
    assert w.save()
    w.parameters_page.idea_edit.setPlainText("私密材料")
    assert w.save()
    QTest.keyClick(bar._state, Qt.Key_Return)
    assert summaries[-1] == "作品已保存 · 可能受影响：世界设定（保留原文）"
    w.parameters_page.idea_edit.setPlainText("尚未保存的修改")
    QTest.mouseClick(bar._state, Qt.LeftButton)
    assert summaries[-1].startswith("作品未保存")
    assert w.save()
    assert len(server) == 1 and QApplication.activeModalWidget() is None
    assert not any(b.text() == "请求记录" for b in w.findChildren(QPushButton))
    assert w.new_project(tmp_path / "新作品")
    QTest.mouseClick(bar._context, Qt.LeftButton)
    assert len(summaries) == 4


def test_chapter_status_checks_actual_content_after_removing_markdown(workspace, tmp_path, monkeypatch):
    from core.generation.novel import RequestRecord, Usage

    w = workspace
    begin(w, tmp_path / "空章节")
    for stage in MATERIALS:
        w._set_material(stage, STAGES[stage])
    assert w.save()
    w.rail.rows["chapters"].click()

    def reply(config, messages, token, *, progress):
        return text_model.Reply("```text\n\n```", RequestRecord(messages, config.provider, "m", "", Usage(), "stop"))

    monkeypatch.setattr(text_model, "complete", reply)
    w.generate_button.click()
    wait(w)
    assert not w.book.chapters and w.generate_button.isEnabled()
    assert w.status._state._text.text() == "第 1 章 · 未返回有效内容"


@pytest.mark.parametrize("outcome", ["config", "failure", "length"])
def test_writing_status_distinguishes_errors_and_partial_output(workspace, monkeypatch, tmp_path, outcome):
    w = workspace
    begin(w, tmp_path / "生成状态")
    w.rail.rows["world"].click()
    calls = []

    def fail_config(provider):
        raise ValueError("请配置服务")

    def reply(config, messages, token, *, progress):
        from core.generation.novel import RequestRecord, Usage

        progress("正在请求模型")
        calls.append(messages)
        if outcome == "failure":
            raise ValueError("无法连接模型服务")
        return text_model.Reply("残缺的结果", RequestRecord(messages, config.provider, "m", "", Usage(), "length"))

    if outcome == "config":
        monkeypatch.setattr(api, "get_config", fail_config)
    monkeypatch.setattr(text_model, "complete", reply)
    w.generate_button.click()
    wait(w)
    state = w.status._state._text.text()
    assert "已生成" not in state and w.problem.isVisible()
    assert {"config": "未发送请求", "failure": "请求失败", "length": "不完整"}[outcome] in state
    assert len(calls) == int(outcome != "config")
    assert w.book.texts["world"] == ("残缺的结果" if outcome == "length" else "")


def test_discussion_preview_without_a_question(workspace, server):
    from core.generation.discussion_context import RULES

    panel = workspace.revision_panel
    assert panel.preview.isEnabled() and not panel.send.isEnabled()
    text, info = preview(panel.preview)
    assert RULES in text and "当前上下文" in info and "【作者的问题】" not in text
    assert "默认上下文 256K（256,000 Token）" in info
    assert "256,000 Token" not in text
    assert "作品材料目录" in text and "作品查阅工具已关闭" in text
    panel.allow_tools.click()
    assert '"name": "read_passage"' in preview(panel.preview)[0]
    assert not workspace.dirty
    panel.attach("第 1 章\n风起了。")
    text, info = preview(panel.preview)
    assert "风起了。" in text and "当前上下文" in info
    assert not panel.send.isEnabled() and not server


def test_discussion_meter_tracks_current_preview_and_project_total(workspace, monkeypatch, server, tmp_path):
    w = workspace
    meter = w.discussion_meter
    panel = w.revision_panel
    assert w.project is None and meter.ring.isVisible() and meter.ring.width() == 16
    assert meter.usage.text() == "作品累计 0 Token" and meter.capacity.text().endswith(" / 256K")
    assert "估算" in meter.ring.toolTip() and "%" in meter.ring.toolTip()
    root = tmp_path / "第一本"
    begin(w, root)

    contexts = []
    original = w._discussion_context

    def context_for_preview(*, preview=False):
        context = original(preview=preview)
        if preview:
            contexts.append(context)
        return context

    monkeypatch.setattr(w, "_discussion_context", context_for_preview)
    for draft in ("甲", "甲乙", "甲乙丙"):
        panel.input.setPlainText(draft)
    assert not contexts
    QTest.qWait(200)
    assert len(contexts) == 1 and "甲乙丙" in contexts[-1].messages[-1].content
    without_tools = meter.capacity.text()
    panel.allow_tools.click()
    QTest.qWait(200)
    assert contexts[-1].allow_tools and meter.capacity.text() != without_tools
    panel.attach("独立引用")
    w.rail.rows["chapters"].click()
    w.chapter_page.chapter.setValue(2)
    QTest.qWait(200)
    assert "第 2 章正文" in contexts[-1].messages[-1].content
    assert "独立引用" in contexts[-1].messages[-1].content

    panel.send.click()
    w._refresh_capacity()
    assert meter.ring.isVisible() and w.status._stop.isVisible()
    assert panel.pending_reply is None and panel.progress.isVisible()
    assert contexts[-1].question == "甲乙丙" and "正在思考" not in str(contexts[-1].messages)
    payload = {"messages": [asdict(message) for message in contexts[-1].messages],
               **api.request_options(w.selected_model()), "tools": tool_specs()}
    estimated = text_model.estimate_tokens(json.dumps(payload, ensure_ascii=False))
    assert meter.capacity.text() == f"约 {estimated:,} / 256K"
    wait(w)
    QTest.qWait(200)
    assert meter.usage.text() == "作品累计 20 Token" and len(server) == 1
    assert "第 1 次回应" in contexts[-1].messages[-2].content
    first_capacity = meter.capacity.text()

    panel.new_button.click()
    assert meter.usage.text() == "作品累计 20 Token"
    QTest.qWait(200)
    assert meter.capacity.text() != first_capacity
    panel.input.setPlainText("另一个会话的问题")
    panel.send.click()
    wait(w)
    assert meter.usage.text() == "作品累计 40 Token"
    panel.history.setCurrentIndex(1)
    assert meter.usage.text() == "作品累计 40 Token"
    QTest.qWait(200)
    assert meter.capacity.text() == first_capacity

    second = tmp_path / "第二本"
    assert w.save() and w.new_project(second)
    assert meter.ring.isVisible() and meter.usage.text() == "作品累计 0 Token"
    panel.input.setPlainText("第二本的问题")
    panel.send.click()
    wait(w)
    assert meter.usage.text() == "作品累计 20 Token"
    assert w.save() and w.open_project(root)
    assert meter.usage.text() == "作品累计 40 Token"
    assert w.open_project(second) and meter.usage.text() == "作品累计 20 Token"


@pytest.mark.parametrize("allow_tools", [False, True])
def test_multiturn_chat_quote_never_edits_the_book(workspace, server, tmp_path, allow_tools):
    w = workspace
    root = tmp_path / "讨论"
    begin(w, root)
    w.rail.rows["chapters"].click()
    panel = w.revision_panel
    panel.allow_tools.setChecked(allow_tools)
    editor = w.chapter_page.editor
    editor.setPlainText("🍃留下这行。\n他没上船。\n雨停了。")
    text = editor.toPlainText()
    c = editor.textCursor()
    c.movePosition(QTextCursor.Start)
    c.movePosition(QTextCursor.NextBlock)
    c.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
    editor.setTextCursor(c)
    panel.quote_button.click()
    assert "他没上船。\n雨停了。" in panel.session.quote
    assert "留下这行" not in panel.session.quote
    panel.input.setPlainText("这句话怎么理解？")
    before, _ = preview(panel.preview)
    panel.send.click()
    wait(w)
    assert len(server) == 1 and before.startswith(display_messages(w.book.last_discussion.messages))
    assert all("256,000 Token" not in message["content"] for message in server[0]["messages"])
    assert ("tools" in server[0]) == allow_tools
    assert "他没上船。\n雨停了。" in server[0]["messages"][-1]["content"]
    assert "留下这行" in str(server) and "最后一班" in str(server) and "未保存" in str(server)
    assert server[0]["messages"][-1]["content"].count("他没上船。") == 1
    assert "第 1 章正文 · 第 2–3 行" in before
    assert not panel.input.toPlainText() and not panel.session.quote
    assert "【作者的问题】" not in preview(panel.preview)[0]
    w.rail.rows["world"].click()
    panel.input.setPlainText("接下来呢？")
    panel.attach("第二次选段")
    assert "第二次选段" in preview(panel.preview)[0]
    panel.remove.click()
    followup, _ = preview(panel.preview)
    assert "上轮引用原文" in followup and "雨停了" in followup
    assert all(x not in followup for x in ("第二次选段", "留下这行"))
    panel.send.click()
    wait(w)
    assert [m["role"] for m in server[1]["messages"]] == ["system", "user", "assistant", "user"]
    assert "第 1 次回应" in server[1]["messages"][2]["content"]
    assert "这句话怎么理解？" in server[1]["messages"][1]["content"]
    assert "第 1 章正文 · 第 2–3 行" in server[1]["messages"][1]["content"]
    assert all(x not in str(server[1]) for x in ("第二次选段", "留下这行"))
    assert editor.toPlainText() == text and w.book.chapters[1] == text
    panel.new_button.click()
    panel.input.setPlainText("单独一段讨论")
    panel.send.click()
    wait(w)
    assert len(server[2]["messages"]) == 2 and "雨停了" not in str(server[2])
    panel.input.setPlainText("还没发出去")
    w.save_button.click()
    assert w.new_project(tmp_path / "另一本")
    assert not panel.session.messages and not panel.input.toPlainText()
    assert w.open_project(root)
    assert panel.input.toPlainText() == "还没发出去" and panel.history.count() == 2
    panel.history.setCurrentIndex(1)
    assert len(panel.session.messages) == 4 and panel.session.messages[0].content == "这句话怎么理解？"
    assert "雨停了" in panel.session.turns[0].quote
    assert panel.session.turns[0].quote_source.first_line == 2
    assert w.book.chapters == {1: text}


def test_discussion_progress_updates_only_the_tail_and_stays_with_its_reply(workspace):
    panel = workspace.revision_panel
    panel.accept_reply("前一轮", "这是较长的回答。\n\n" * 40, DiscussionTurn(0, "world", None, ""))
    panel.input.setPlainText("查阅各章")
    panel.begin_pending(DiscussionTurn(2, "world", None, ""))
    QApplication.processEvents()
    bar = panel.scroll.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(20)
    first = panel.messages.itemAt(0).widget()
    for chapter in range(1, 6):
        panel.lookup_finished(f"已查阅第 {chapter} 章正文")
        panel.set_progress("正在结合查阅结果继续思考…")
    QApplication.processEvents()
    assert bar.value() == 20 and first is panel.messages.itemAt(0).widget()
    assert "共 5 条" in panel.progress.text()
    assert "第 2 章" not in panel.progress.text() and "第 5 章" in panel.progress.text()
    panel.finish_pending("已核对。")
    panel.new_button.click()
    QApplication.processEvents()
    assert not any(label.isVisible() for label in panel.findChildren(QLabel, "NovelLookup"))
    panel.history.setCurrentIndex(1)
    QApplication.processEvents()
    assert any(label.isVisible() and "共 5 条" in label.text() for label in panel.findChildren(QLabel, "NovelLookup"))


def test_live_discussion_steps_stay_out_of_book_and_writing_status(workspace, monkeypatch, tmp_path):
    w = workspace
    root = tmp_path / "动态讨论"
    begin(w, root)
    w.rail.rows["chapters"].click()
    w.chapter_page.chapter.setValue(3)
    w.chapter_page.editor.setPlainText("第三章的私密原文。")
    panel = w.revision_panel
    panel.allow_tools.click()
    panel.input.setPlainText("她见过铜牌吗？")
    panel.attach("第 3 章正文\n铜牌")
    allow_lookup, allow_answer = threading.Event(), threading.Event()
    original = discussion.run_tool
    calls = []

    def lookup(*args):
        assert allow_lookup.wait(10)
        return original(*args)

    async def reply(config, messages, token, tools):
        calls.append(list(messages))
        if len(calls) == 1:
            call = SimpleNamespace(id="lookup", type="function", function=SimpleNamespace(
                name="read_chapter", arguments='{"chapter":3}'))
            msg = SimpleNamespace(tool_calls=[call], content=None)
            reason = "tool_calls"
        else:
            assert allow_answer.wait(10)
            msg = SimpleNamespace(content="没有提及。")
            reason = "stop"
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=reason, message=msg)])

    monkeypatch.setattr(discussion, "run_tool", lookup)
    monkeypatch.setattr(text_model, "request_chat", reply)
    try:
        panel.send.click()
        wait_until(lambda: "正在查阅第 3 章正文" in panel.progress.text())
        assert panel.progress.isVisible() and not panel.session.messages
        assert "已查阅" not in panel.progress.text()
        assert not w.status.tasks.isVisible() and w.status._stop.isVisible()
        assert w.save()
        saved = ProjectFile.open(root)[1].conversations[0]
        assert not saved.messages and saved.draft == "她见过铜牌吗？" and "铜牌" in saved.quote
        allow_lookup.set()
        wait_until(lambda: len(calls) == 2 and "继续思考" in panel.progress.text())
        assert "已查阅第 3 章正文" in panel.progress.text()
        assert "查阅" not in w.status._state._text.text() + w.status.context()
        assert all(value not in panel.progress.text() for value in
                   ("私密原文", "read_chapter", "chapter", "test-only-key", "example.invalid", "{"))
    finally:
        allow_lookup.set()
        allow_answer.set()
    wait(w)
    assert not panel.progress.isVisible()
    assert panel.findChild(QLabel, "NovelLookup").text() == "已查阅第 3 章正文"
    assert panel.session.messages[-1].content == "没有提及。"
    assert "已查阅第 3 章正文" not in preview(panel.preview)[0]
    assert w.save()
    raw = (root / FILENAME).read_text(encoding="utf-8")
    assert all(text not in raw for text in ("正在思考", "已查阅第 3 章正文", "正在查阅", "回复完成"))
    assert w.open_project(root)
    assert not panel.progress.isVisible()
    assert not any(label.isVisible() for label in panel.findChildren(QLabel, "NovelLookup"))


@pytest.mark.parametrize("final_total", [7, None])
def test_discussion_tools_show_read_only_sources_and_keep_send_time_chapter(
    workspace, monkeypatch, tmp_path, final_total,
):
    from types import SimpleNamespace

    w = workspace
    begin(w, tmp_path / "主动查阅")
    w._set_material("world", "只有渡口能退票。")
    w._set_material("scenes", "## 第 1 章 过河\n沈宁退旧票。")
    w.rail.rows["chapters"].click()
    w.chapter_page.editor.setPlainText("退票\n渡口有风。")
    panel = w.revision_panel
    panel.allow_tools.setChecked(True)
    panel.input.setPlainText("这里能退票吗？")
    calls = []

    async def respond(config, messages, token, tools):
        calls.append(list(messages))
        assert len(tools) == 6
        if len(calls) == 1:
            world = SimpleNamespace(type="function", id="world-1", function=SimpleNamespace(
                name="read_material", arguments='{"stage":"world"}'))
            chapter = SimpleNamespace(type="function", id="chapter-1", function=SimpleNamespace(
                name="read_chapter", arguments='{"chapter":1}'))
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(
                content=None, tool_calls=[world, chapter]))], usage=SimpleNamespace(total_tokens=11))
        assert "只有渡口能退票" in messages[-2]["content"]
        assert "渡口有风" in messages[-1]["content"]
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
            content="可以。见世界设定第 1 行。"))], usage=SimpleNamespace(total_tokens=final_total))

    monkeypatch.setattr(text_model, "request_chat", respond)
    before, _ = preview(panel.preview)
    unsent = ("只有渡口能退票", "渡口有风", "沈宁退旧票")
    assert "最后一班" in before and "第 1 章 过河" in before
    assert all(x not in before for x in unsent)
    assert "当前讨论对象】第 1 章正文（未保存）" in before
    panel.send.click()
    assert panel.findChild(MaterialPreview, "NovelUserMessage").toPlainText() == "这里能退票吗？"
    assert not panel.session.messages and "正在思考" in panel.progress.text()
    w.chapter_page.chapter.setValue(2)
    w.chapter_page.editor.setPlainText("下一章在码头。")
    wait(w)
    assert len(calls) == 2 and "下一章" not in str(calls)
    expected = "作品累计 18 Token" if final_total else "作品累计 11 Token（不含缺失）"
    assert w.discussion_meter.usage.text() == expected
    if final_total is None:
        assert "1 次请求缺少实测用量" in w.discussion_meter.usage.toolTip()
    assert all(x not in str(calls[0]) for x in unsent)
    assert panel.session.turns[0].chapter == 1 and "第 2 章" in panel.target.text()
    assert not panel.progress.isVisible()
    assert panel.findChild(QLabel, "NovelLookup").text() == "已查阅世界设定\n已查阅第 1 章正文"
    source_button = next(button for button in panel.findChildren(QPushButton) if button.text().startswith("来源"))
    sources, _ = preview(source_button)
    assert "第 1 章正文 · 第 1–2 行（未保存）" in sources
    assert "世界设定 · 第 1 行（未保存）" in sources
    assert w.book.chapters == {1: "退票\n渡口有风。", 2: "下一章在码头。"}


@pytest.fixture
def lookup_requests(workspace, monkeypatch, tmp_path):
    begin(workspace, tmp_path / "本轮查阅")
    workspace.rail.rows["chapters"].click()
    workspace.chapter_page.chapter.setValue(5)
    workspace.chapter_page.editor.setPlainText("沈宁捡到一枚铜牌。")
    workspace.chapter_page.chapter.setValue(6)
    workspace.chapter_page.editor.setPlainText("他认出了柜台上的铜牌。")
    panel = workspace.revision_panel
    panel.attach("第 6 章正文（未保存）\n他认出了柜台上的铜牌。", DiscussionSource("chapters", 6, 1, 1, True))
    panel.input.setPlainText("他在第 5 章见过铜牌吗？")
    requests = []

    async def respond(config, messages, token, tools):
        requests.append((list(messages), tools))
        if len(requests) == 1:
            msg = SimpleNamespace(content=json.dumps({
                "type": "request_work_access", "answer": "这里只写了他认出铜牌。",
                "missing": "是否在第 5 章见过铜牌", "materials": "第 5 章正文", "reason": "核对首次出现的时间。",
            }, ensure_ascii=False))
        elif tools and len(requests) == 2:
            call = SimpleNamespace(type="function", id="lookup", function=SimpleNamespace(
                name="read_chapter", arguments='{"chapter":5}'))
            msg = SimpleNamespace(content=None, tool_calls=[call])
        else:
            msg = SimpleNamespace(content="见过，见第 5 章正文第 1 行。" if tools else "谢谢。")
        reason = "tool_calls" if getattr(msg, "tool_calls", None) else "stop"
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=reason, message=msg)],
                               usage=SimpleNamespace(total_tokens=10 * len(requests)))

    monkeypatch.setattr(text_model, "request_chat", respond)
    panel.send.click()
    wait(workspace)
    assert len(requests) == 1 and not requests[0][1]
    assert "捡到" not in str(requests[0]) and "request_work_access" in str(requests[0])
    assert panel.access_request and panel.approve_access.isVisible() and panel.approve_access.isEnabled()
    assert not workspace.rail.model_combo.isEnabled()
    assert not workspace.rail.config_button.isEnabled()
    assert panel.decline_access.isVisible() and panel.cancel_access.isVisible()
    assert not panel.new_button.isEnabled() and not panel.allow_tools.isEnabled()
    assert not panel.input.isVisible() and panel.progress.isVisible()
    assert "等待你决定是否允许本轮查阅" in panel.progress.text()
    assert not workspace.chapter_page.editor.isReadOnly() and not workspace.chat_runner.busy
    assert workspace.book.total_tokens == 10 and workspace.book.last_discussion is None
    return requests


@pytest.mark.parametrize("choice", ["allowed", "declined", "cancelled"])
def test_lookup_decision_in_panel(workspace, lookup_requests, tmp_path, choice):
    w = workspace
    panel = w.revision_panel
    request = panel.access_request
    w._refresh_capacity()
    estimated = w.discussion_meter.capacity.text()
    assert "允许本轮查阅后" in w.discussion_meter.capacity.toolTip()
    w.chapter_page.chapter.setValue(5)
    w.chapter_page.editor.setPlainText("等待授权时作者改为捡到钥匙。")
    w.rail.rows["world"].click()
    w._refresh_capacity()
    assert estimated == w.discussion_meter.capacity.text()
    w._discuss()
    assert len(lookup_requests) == 1
    button = {"allowed": panel.approve_access, "declined": panel.decline_access, "cancelled": panel.cancel_access}
    button[choice].click()
    panel.access_decided.emit(request, "allowed")
    wait(w)
    panel.access_decided.emit(request, "allowed")
    assert not panel.access_request and panel.pending_reply is None
    assert not panel.progress.isVisible()
    assert panel.input.isVisible() and not panel.input.isReadOnly()
    assert panel.new_button.isEnabled() and panel.allow_tools.isEnabled() and not panel.allow_tools.isChecked()
    assert w.rail.model_combo.isEnabled() and w.rail.config_button.isEnabled()
    assert len(panel.session.messages) == 2 and len(panel.session.turns) == 1
    turn = panel.session.turns[0]
    assert turn.chapter == 6 and "他认出" in turn.quote and turn.quote_source.unsaved
    reply = panel.session.messages[-1].content
    assert "request_work_access" not in reply and "正在思考" not in reply
    if choice == "allowed":
        assert len(lookup_requests) == 3 and len(lookup_requests[1][1]) == 6
        assert lookup_requests[1][0][1:] == lookup_requests[0][0][1:]
        payload = {"messages": lookup_requests[1][0], **api.request_options(w.selected_model()), "tools": tool_specs()}
        expected = text_model.estimate_tokens(json.dumps(payload, ensure_ascii=False))
        assert estimated == f"约 {expected:,} / 256K"
        assert "捡到一枚铜牌" in lookup_requests[2][0][-1]["content"] and "钥匙" not in str(lookup_requests)
        assert "见过" in reply
        assert DiscussionSource("chapters", 5, 1, 1, True) in turn.sources
        assert w.book.total_tokens == 60 and w.book.last_discussion.attempted == 3
    else:
        assert len(lookup_requests) == 1 and w.book.total_tokens == 10
        if choice == "cancelled":
            assert "已取消" in reply and w.book.last_discussion is None
        else:
            assert "这里只写了" in reply and "尚不能确认" in reply
            assert w.book.last_discussion.access.decision == "declined"
    assert w.discussion_meter.usage.text() == f"作品累计 {w.book.total_tokens} Token"
    assert w.save() and w.open_project(tmp_path / "本轮查阅")
    assert panel.session.messages[-1].content == reply and len(panel.session.turns) == 1
    panel.input.setPlainText("好的。")
    panel.send.click()
    wait(w)
    messages, tools = lookup_requests[-1]
    assert not tools and [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert messages[2]["content"] == reply
    assert sum(m["content"].count("他在第 5 章见过铜牌吗？") for m in messages) == 1


def test_disabled_style_revokes_only_style_during_chapter_request(workspace, lookup_requests):
    w = workspace
    w._navigate("parameters")
    w.parameters_page.style_enabled.click()
    assert w.revision_panel.access_request
    w.revision_panel.approve_access.click()
    wait(w)
    assert len(lookup_requests) == 3 and "prose_style" not in str(lookup_requests[1][1])
    assert "捡到一枚铜牌" in lookup_requests[2][0][-1]["content"]


def test_style_switch_resolves_pending_style_request(workspace, monkeypatch):
    panel = workspace.revision_panel
    calls = []

    async def respond(config, messages, token, tools):
        calls.append(messages)
        content = json.dumps(dict(type="request_work_access", answer="有限改写", missing="文风",
                                  materials="正文文笔风格", reason="保持一致"))
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=content))])

    monkeypatch.setattr(text_model, "request_chat", respond)
    panel.input.setPlainText("请帮我改写。")
    panel.send.click()
    wait(workspace)
    stale = panel.access_request
    assert stale
    workspace.parameters_page.style_enabled.click()
    assert not panel.access_request and "有限改写" in panel.session.messages[-1].content
    panel.access_decided.emit(stale, "allowed")
    assert len(calls) == 1 and not workspace.busy


def test_lookup_does_not_follow_project_or_survive_reopen(workspace, lookup_requests, tmp_path):
    w = workspace
    panel = w.revision_panel
    stale = panel.access_request
    assert w.save() and w.new_project(tmp_path / "另一本")
    with pytest.raises(ValueError, match="已处理"):
        stale.take_context()
    panel.access_decided.emit(stale, "allowed")
    assert not panel.access_request and not panel.session.messages and w.book.total_tokens == 0
    assert w.rail.model_combo.isEnabled()
    assert w.open_project(tmp_path / "本轮查阅")
    panel.access_decided.emit(stale, "allowed")
    assert not panel.access_request and panel.pending_reply is None and panel.history.isEnabled()
    assert "尚不能确认" in panel.session.messages[-1].content
    assert w.book.total_tokens == 10 and len(lookup_requests) == 1


def test_lookup_error_keeps_limited_reply_and_only_counts_new_attempt(workspace, lookup_requests, monkeypatch):
    w = workspace
    panel = w.revision_panel

    async def fail(*args):
        raise ValueError("查阅服务暂不可用")

    monkeypatch.setattr(text_model, "request_chat", fail)
    panel.approve_access.click()
    wait(w)
    assert w.book.last_discussion is None and (w.book.total_tokens, w.book.missing_usage) == (10, 1)
    assert len(panel.session.messages) == 2 and "查阅服务暂不可用" in panel.session.messages[-1].content
    assert "这里只写了他认出铜牌" in panel.session.messages[-1].content
    assert panel.access_request is None and panel.history.isEnabled() and not panel.allow_tools.isChecked()


def test_switch_close_open_save_and_discard_preserve_the_right_project(workspace, tmp_path, monkeypatch):
    w = workspace
    root = tmp_path / "原作"
    begin(w, root)
    w.rail.rows["world"].click()
    w._set_material("world", "未保存设定")
    w.revision_panel.input.setPlainText("未保存讨论")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Cancel)
    w.window().navigation.setCurrentIndex(2)
    assert w.window().current is w and w.dirty
    assert not w.open_project(root) and not w.new_project(tmp_path / "空作品")
    assert not (tmp_path / "空作品").exists()
    close = QCloseEvent()
    w.window().closeEvent(close)
    assert not close.isAccepted()
    assert w.project.root == root.resolve()
    assert w.pages["world"].editor.toPlainText() == "未保存设定"
    with monkeypatch.context() as bad_disk:
        bad_disk.setattr(QMessageBox, "question", lambda *_: QMessageBox.Save)

        def fail(*_):
            raise PermissionError("不可写")

        bad_disk.setattr(novel_store, "_replace", fail)
        assert not w.can_leave() and not w.can_close()
        assert w.status._state._text.text() == "保存失败"
        assert "不可写" in w.problem.text() and w.dirty
        assert "未保存设定" not in (root / FILENAME).read_text(encoding="utf-8")
        assert w.revision_panel.input.toPlainText() == "未保存讨论"
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Save)
    assert w.can_leave() and not w.dirty
    assert ProjectFile.open(root)[1].texts["world"] == "未保存设定"
    w._set_material("world", "此次放弃")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Discard)
    assert not w.open_project(tmp_path / "不存在")
    assert w.pages["world"].editor.toPlainText() == "此次放弃"
    assert w.can_leave() and not w.dirty
    assert w.pages["world"].editor.toPlainText() == "未保存设定"


def test_empty_reply_and_connection_error_preserve_input(workspace, monkeypatch, tmp_path):
    w = workspace
    begin(w, tmp_path / "作品")
    w.rail.rows["world"].click()
    calls = []

    async def fail(config, messages, token, tools):
        calls.append(messages)
        raise ValueError("模拟断网")

    monkeypatch.setattr(text_model, "request_chat", fail)
    panel = w.revision_panel
    panel.input.setPlainText("请帮我分析")
    panel.attach("不要丢失引用")
    panel.send.click()
    wait(w)
    assert len(calls) == 1 and "模拟断网" in panel.session.messages[1].content
    assert not w.problem.isVisible() and not panel.progress.isVisible()
    assert panel.session.messages[0].content == "请帮我分析"
    assert "请求失败" in panel.session.messages[1].content
    assert panel.session.quote == "" and not panel.input.toPlainText() and not panel.send.isEnabled()

    def empty(config, messages, token, *, progress):
        from core.generation.novel import RequestRecord, Usage

        calls.append(messages)
        return text_model.Reply("", RequestRecord(messages, config.provider, "m", "", Usage(5, 4), "stop"))

    monkeypatch.setattr(text_model, "complete", empty)
    w.generate_button.click()
    wait(w)
    assert "未返回文字" in w.problem.text() and w.generate_button.isEnabled()
    assert len(calls) == 2 and w.discussion_meter.usage.text() == "作品累计 9 Token（不含缺失）"
    assert not w.pages["world"].editor.toPlainText()
    assert w.parameters_page.title_edit.text() == "渡口"


def test_open_old_work_and_edit_only_new_file(workspace, tmp_path):
    w = workspace
    path = tmp_path / "旧作"
    path.mkdir()
    old = path / "parameters.txt"
    text = "Novel Title: 渡船\nModel: deepseek\n"
    old.write_text(text, encoding="utf8")
    assert w.open_project(path)
    assert w.rail.work_title.text() == "渡船" and w.selected_model() == "deepseek"
    assert "旧作品" in w.status._context.text() and not (path / FILENAME).exists()
    w.parameters_page.idea_edit.setPlainText("儿时的事")
    w.save_button.click()
    assert old.read_text(encoding="utf8") == text
    assert w.open_project(path) and w.parameters_page.idea_edit.toPlainText() == "儿时的事"


def test_changing_pages_while_waiting_keeps_the_original_target(workspace, tmp_path, server):
    w = workspace
    root = tmp_path / ("长路径作品" * 12)
    begin(w, root)
    for stage in MATERIALS:
        w._set_material(stage, "手填的上游材料")
    w.chapter_page.editor.setPlainText("第一章")
    w.save_button.click()
    w.rail.rows["chapters"].click()
    w.chapter_page.chapter.setValue(2)
    w.generate_button.click()
    assert w.busy and not w.chapter_page.chapter.isEnabled()
    w.rail.rows["characters"].click()
    assert w.stage == "characters" and w.pages["characters"].editor.isReadOnly()
    wait(w)
    assert len(server) == 1 and w.stage == "characters"
    assert w.book.chapters[1] == "第一章" and w.book.chapters[2].startswith("第 1 次回应")
    assert w.book.texts["characters"] == "手填的上游材料"
    assert "第 2 章" in w.status._state._text.text() and w.dirty
    assert str(root.resolve()) in w.status._context.toolTip()
    assert w.chapter_page.chapter.isEnabled() and w.pages["characters"].editor.isReadOnly()


def test_material_render_quote_save_and_plain_chapter(workspace, tmp_path, monkeypatch):
    from core.generation.novel import RequestRecord, Usage

    w = workspace
    root = tmp_path / "排版"
    begin(w, root)
    source = (
        "## 第 1 章 渡口\n\n**本章推进：**末班船停航。\n钟快了七分钟。\n\n"
        "- **目标：**回家\n- **阻力**：大雨\n\n| 人物 | 行动 |\n| --- | --- |\n| 甲 | 退票 |\n"
    )
    calls = []

    def reply(config, messages, token, *, progress):
        calls.append(messages)
        text = source if len(calls) <= 4 else "# 第一章 渡口\n\n　　**雨停了。**\n"
        return text_model.Reply(text, RequestRecord(messages, config.provider, "m", "", Usage(), "stop"))

    monkeypatch.setattr(text_model, "complete", reply)
    for stage in MATERIALS:
        w.rail.rows[stage].click()
        page = w.pages[stage]
        assert page.editor.isVisible() and page.editor.isReadOnly()
        w.generate_button.click()
        wait(w)
        assert page.editor.isVisible() and page.editor.isReadOnly()
        assert w.book.texts[stage] == source
        rendered = page.editor.toPlainText()
        assert "本章推进：末班船停航。\n钟快了七分钟。" in rendered and "**" not in rendered
        doc = page.editor.document()
        assert doc.begin().blockFormat().headingLevel() == 2
        assert doc.find("目标").charFormat().fontWeight() >= 600
        assert doc.find("回家").currentList() is not None
        assert doc.find("退票").currentTable() is not None
        assert page.editor.textCursor().position() == 0
        page.editor.setTextCursor(doc.find("目标：回家"))
        w.revision_panel.quote_button.click()
        assert w.revision_panel.session.quote == STAGES[stage] + "（未保存）\n目标：回家"
        assert w.save() and w.saved.texts[stage] == source
    assert w.open_project(root)
    assert all(w.book.texts[key] == source for key in MATERIALS)
    w.rail.rows["chapters"].click()
    assert not w.chapter_page.editor.isReadOnly()
    before, _ = preview(w.preview_button)
    assert "**本章推进：**末班船停航。" in before and "只输出纯文本" in before
    w.generate_button.click()
    wait(w)
    assert len(calls) == 5 and display_messages(calls[-1]) == before
    assert w.chapter_page.editor.toPlainText() == "第一章 渡口\n\n　　雨停了。\n"
    author_text = "# 作者保留的字面符号\n\n　　**字样**"
    w.chapter_page.editor.setPlainText(author_text)
    assert w.save() and w.open_project(root)
    assert w.chapter_page.editor.toPlainText() == author_text == w.book.chapters[1]
    assert w.new_project(tmp_path / "空白作品")
    w.rail.rows["world"].click()
    assert w.pages["world"].editor.isVisible() and w.pages["world"].editor.isReadOnly()
    assert w.pages["world"].editor.document().isEmpty()


def test_preview_preserves_code_and_ignores_embedded_html(workspace):
    page = workspace.pages["world"]
    source = (
        "```markdown\n## 标题\n\n**目标：**回家\n\n"
        "示例 `**标签：**原文`\n\n<img src='file:///image.png'>\n```\n"
    )
    workspace._set_material("world", source)
    assert page.editor.toPlainText().startswith("标题\n目标：回家")
    assert "**标签：**原文" in page.editor.toPlainText()
    assert "<img src=" in page.editor.toPlainText()
    assert workspace.book.texts["world"] == source


def test_long_discussion_reflows_markdown_and_retains_sources(workspace, tmp_path):
    from PySide6.QtWidgets import QSplitter, QTextEdit

    from core.generation.novel import DiscussionSource, DiscussionTurn

    root = tmp_path / "多轮讨论"
    w = workspace
    begin(w, root)
    w.window().resize(1600, 870)
    panel = w.revision_panel
    splitter = w.findChild(QSplitter)
    text = ("## 三次生效\n\n- **童年：笑。** 旧楼的灯没亮。\n- **成年：**回家\n\n"
            "1. 第一步\n2. 第二步\n\n> 这是一句引文。\n\n"
            "| 人物 | 行动 |\n| --- | --- |\n| 林深 | 敲门 |\n\n"
            + "他走到楼梯口，把钥匙收回去。\n\n" * 36 + "这是最后一句。")
    for i in (0, 2):
        turn = DiscussionTurn(i, "world", None, "世界设定\n" + "引用原文。" * 80,
                              (DiscussionSource("world", None, 1, 2),))
        panel.accept_reply("请保留 **原文**。" * 25, text, turn)
    QApplication.processEvents()
    history = panel.scroll
    bar = history.verticalScrollBar()
    replies = history.findChildren(QTextEdit, "NovelReply")
    answer = replies[-1]
    doc = answer.document()
    assert doc.begin().blockFormat().headingLevel() == 2
    assert doc.find("童年").charFormat().fontWeight() >= 600
    assert doc.find("第一步").currentList() and doc.find("敲门").currentTable()
    assert doc.find("人物").currentTable().cellAt(0, 0).firstCursorPosition().block().text() == "人物"
    assert doc.find("这是一句引文").blockFormat().leftMargin() > 0
    assert answer.toPlainText().endswith("这是最后一句。")
    assert "**原文**" in history.findChild(QTextEdit, "NovelUserMessage").toPlainText()
    answer.setTextCursor(doc.find("最后一句"))
    for width in (520, 310, 375, 410, 278, 520):
        splitter.setSizes([splitter.width() - width, width])
        QApplication.processEvents()
        assert bar.value() == bar.maximum() > 0
        assert answer.textCursor().selectedText() == "最后一句"
        for i in range(panel.messages.count()):
            widget = panel.messages.itemAt(i).widget()
            if isinstance(widget, QTextEdit):
                assert widget.viewport().height() >= widget.document().size().height()
                assert widget.verticalScrollBar().maximum() == 0
                assert widget.width() <= history.viewport().width()
        last = panel.messages.itemAt(panel.messages.count() - 1).widget()
        assert last.geometry().bottom() < history.widget().height()
    cursor = QTextCursor(doc.findBlockByNumber(18))
    bar.setValue(answer.y() + answer.cursorRect(cursor).top())
    for width in (310, 420, 520):
        splitter.setSizes([splitter.width() - width, width])
        QApplication.processEvents()
        assert abs(answer.y() + answer.cursorRect(cursor).top() - bar.value()) < 30
    assert w.save() and w.open_project(root)
    assert panel.session.messages[-1].content == text
    assert panel.messages.itemAt(panel.messages.count() - 2).widget().toPlainText().endswith("这是最后一句。")


def test_material_edit_preview_quote_and_saved_generation(workspace, server, tmp_path):
    from PySide6.QtWidgets import QSplitter

    w = workspace
    root = tmp_path / "手写作品"
    begin(w, root)
    expected = {}
    for stage in MATERIALS:
        w.rail.rows[stage].click()
        page = w.pages[stage]
        assert page.preview_button.isChecked() and page.editor.isVisible()
        page.edit_button.click()
        assert page.source.isVisible() and not page.source.isReadOnly()
        text = f"## {STAGES[stage]}\n\n**渡口**\n\n**渡口**\n"
        page.source.insertPlainText(text)
        page.source.insertPlainText("尾行")
        expected[stage] = text + "尾行"
        assert w.dirty and not w.generate_button.isEnabled()
        assert w.book.texts[stage] == expected[stage]
        page.preview_button.click()
        assert "**" not in page.editor.toPlainText() and "尾行" in page.editor.toPlainText()
        page.edit_button.click()
        page.source.undo()
        assert w.book.texts[stage] == text
        page.source.redo()
        cursor = page.source.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.movePosition(QTextCursor.PreviousBlock)
        cursor.select(QTextCursor.LineUnderCursor)
        page.source.setTextCursor(cursor)
        w.findChild(QSplitter).setSizes([690, 380])
        w.rail.rows["parameters"].click()
        w.rail.rows[stage].click()
        assert page.source.isVisible() and page.source.textCursor().selectedText() == "**渡口**"
        w.revision_panel.quote_button.click()
        context = w._discussion_context(preview=True)
        assert context.quote_source.first_line == context.quote_source.last_line == 5
        assert context.quote_source.unsaved and expected[stage] in context.messages[-1].content
        w.rail.rows["chapters"].click()
        w.generate_button.click()
        assert "先保存" in w.problem.text() and not server
        w.rail.rows[stage].click()
        page.source.setFocus()
        saved = QEventLoop()
        w.save_button.clicked.connect(saved.quit)
        QTest.keyClick(page.source, Qt.Key_S, Qt.ControlModifier)
        QTimer.singleShot(1000, saved, saved.quit)
        saved.exec()
        w.save_button.clicked.disconnect(saved.quit)
        assert not w.dirty and w.saved.texts[stage] == expected[stage]
    assert w.open_project(root) and w.book.texts == expected
    for stage in MATERIALS:
        page = w.pages[stage]
        assert page.preview_button.isChecked() and page.source.toPlainText() == expected[stage]
        assert not page.source.document().isUndoAvailable()
    w.rail.rows["chapters"].click()
    w.generate_button.click()
    wait(w)
    assert len(server) == 1
    assert all(text in server[0]["messages"][1]["content"] for text in expected.values())


def test_material_generation_locks_source_and_resets_for_new_work(workspace, server, tmp_path):
    w = workspace
    begin(w, tmp_path / "生成作品")
    w.rail.rows["world"].click()
    page = w.pages["world"]
    page.edit_button.click()
    w.generate_button.click()
    assert w.runner.busy and page.source.isReadOnly()
    QTest.keyClicks(page.source, "blocked")
    assert not page.source.toPlainText()
    wait(w)
    assert page.preview_button.isChecked() and len(server) == 1
    page.edit_button.click()
    assert page.source.toPlainText() == w.book.texts["world"] and not page.source.isReadOnly()
    page.source.insertPlainText("手改")
    assert w.save() and w.new_project(tmp_path / "另一部")
    assert page.preview_button.isChecked() and not page.source.toPlainText()
    assert not page.source.document().isUndoAvailable()


def test_copy_reply_markdown_into_material(workspace, monkeypatch):
    from core.generation.novel import DiscussionTurn

    w = workspace
    panel = w.revision_panel
    paragraph = "- **归来：心里那点暖意。** " + "他走到楼梯口。" * 40
    section = "## 三次生效\n\n- **童年：笑。** 灯坏了。\n\n" + paragraph
    raw = "建议如下。\n\n" + section + "\n\n这是说明。"
    panel.accept_reply("怎么改？", raw, DiscussionTurn(0, "world", None, ""))
    reply = panel.messages.itemAt(3).widget()
    w.rail.rows["world"].click()
    page = w.pages["world"]
    page.edit_button.click()
    for start, end, expected in (
        ("归来", "口。", paragraph),
        ("三次生效", "口。", section),
        ("心里", "暖意", "**心里那点暖意**"),
        ("他走到", "楼梯口", "他走到楼梯口"),
    ):
        doc = reply.document()
        cursor = doc.find(start)
        cursor.setPosition(cursor.selectionStart())
        last = doc.find(end, cursor).selectionEnd()
        if end == "口。":
            last = doc.find("这是说明").selectionStart() - 1
        cursor.setPosition(last, QTextCursor.KeepAnchor)
        reply.setTextCursor(cursor)
        data = reply.createMimeDataFromSelection()
        page.source.insertFromMimeData(data)
        assert w.book.texts["world"] == expected
        assert "**" not in data.text()
        page.source.undo()
        assert not w.book.texts["world"]
    copied = []
    monkeypatch.setattr(QApplication.clipboard(), "setText", copied.append)
    next(b for b in panel.findChildren(QPushButton) if b.text() == "复制整条原文").click()
    assert copied == [raw]


def test_partial_bold_stays_markdown_only_in_materials(workspace, tmp_path):
    w = workspace
    root = tmp_path / "复制选段"
    begin(w, root)
    panel = w.revision_panel
    panel.accept_reply("哪里？", "门边的 **铜牌和钥匙** 还在。", DiscussionTurn(0, "world", None, ""))
    reply = panel.messages.itemAt(3).widget()
    reply.setTextCursor(reply.document().find("铜牌"))
    data = reply.createMimeDataFromSelection()
    w.pages["world"].source.insertFromMimeData(data)
    w.chapter_page.editor.insertFromMimeData(data)
    assert w.save() and w.open_project(root)
    assert w.book.texts["world"] == "**铜牌**"
    assert w.book.chapters[1] == "铜牌"


def test_discussion_excerpt_and_literal_quote_survive_reopen(workspace, tmp_path, monkeypatch):
    w = workspace
    root = tmp_path / "历史引用"
    begin(w, root)
    panel = w.revision_panel
    panel.session.messages.extend([Message("user", "读起来如何？"), Message("assistant", "流畅。")] * 14)
    source = DiscussionSource("chapters", 2, 4, 5, unsaved=True)
    text = "　**等等**。\n  # 还有一句。"
    panel.accept_reply("这句话如何？", "语气急切。", DiscussionTurn(
        28, "chapters", 2, source.label + "\n" + text, quote_source=source))
    panel.input.setPlainText("请逐字贴出上轮选段。")
    before, _ = preview(panel.preview)
    raw = "**语气急切**\n[[HISTORICAL_QUOTE]]"
    sent = []

    async def respond(config, messages, token, tools):
        sent.append(messages)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop",
                                                        message=SimpleNamespace(content=raw, tool_calls=[]))])

    monkeypatch.setattr(text_model, "request_chat", respond)
    panel.send.click()
    wait(w)
    trace = w.book.last_discussion
    assert sent == [[asdict(m) for m in trace.messages]]
    assert before.startswith(display_messages(trace.messages)) and "历史仅为摘录" in before
    assert len(trace.messages) <= 27
    passage = f"{text}\n（当时版本 · {source.label}）"
    assert panel.session.messages[-1].content == "**语气急切**\n" + passage
    w.save_button.click()
    assert w.new_project(tmp_path / "空白作品")
    assert w.open_project(root)
    assert len(panel.session.messages) == 32
    assert w.book.last_discussion.rounds[-1].text == raw
    assert panel.session.messages[-1].content == "**语气急切**\n" + passage
    assert any(widget.toPlainText() == passage for widget in panel.findChildren(MaterialPreview, "NovelQuote"))
