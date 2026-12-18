"""通过真实 Qt 控件、任务通道和 OpenAI SDK 验收单阶段工作区，网络使用内存服务。"""
import json
import os

import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from openai import AsyncOpenAI
from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel, QMessageBox, QPushButton

from core.common import api_providers as api
from core.generation import novel_store, text_model
from core.generation.novel import MATERIALS, STAGES
from core.generation.novel_store import FILENAME, ProjectFile
from core.generation.writing import display_messages
from core.gui import theme
from core.gui.main_window import MainWindow
from core.gui.pages.novel.content_page import PromptDialog


def wait(workspace):
    if workspace.busy:
        loop = QEventLoop()
        workspace.runner.task_finished.connect(loop.quit)
        QTimer.singleShot(15000, loop, loop.quit)
        loop.exec()
    QApplication.processEvents()
    assert not workspace.busy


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
        provider, "https://example.invalid/v1", "writer", "test-only-key"))
    monkeypatch.setattr(api, "AsyncOpenAI", factory)
    return calls


@pytest.fixture
def workspace(tmp_path, monkeypatch, server):
    app = QApplication.instance() or QApplication([])
    monkeypatch.chdir(tmp_path)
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
    controls = [x.text() for cls in (QPushButton, QLabel) for x in w.host.findChildren(cls)]
    for removed in ("待复审", "重新生成", "质量闭环", "工作流总览", "运行完整流程",
                    "未开始", "部分完成", "已完成", "阶段详情", "分步生成", "应用所选"):
        assert not any(removed in label for label in controls)
    assert not server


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
        w.generate_button.click()
        w.generate_button.click()
        wait(w)
        assert w.stage == key and not w.generate_button.isEnabled()
        assert len(server) == number and editor.toPlainText() == f"第 {number} 次回应\n\n第二段 🍃\n"
        assert w.dirty and w.save_button.isEnabled()
        assert "输入 13" in w.status._right.text() and f"作品累计 {number * 20}" in w.status._right.text()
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
        text = f"作者第 {number} 处改动\n\n  保留空白\n"
        editor.setPlainText(text)
        previous.append(text)
        w.save_button.click()
        assert not w.dirty and w.stage == key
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
    w.pages["world"].editor.setPlainText("新规则：只收纸票。")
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
    assert "世界设定" in w.problem.text() and "人物设计" in w.problem.text()
    assert not server and w.stage == "structure"
    w.pages["world"].editor.setPlainText("新规则")
    w.generate_button.click()
    assert "已修改" in w.problem.text() and not server
    for stage in MATERIALS:
        w.pages[stage].editor.setPlainText(f"手写{stage}")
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


def test_multiturn_chat_quote_never_edits_the_book(workspace, server, tmp_path):
    w = workspace
    root = tmp_path / "讨论"
    begin(w, root)
    w.rail.rows["chapters"].click()
    panel = w.revision_panel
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
    assert len(server) == 1 and before == display_messages(w.book.requests["chat"].messages)
    assert "他没上船。\n雨停了。" in server[0]["messages"][-1]["content"]
    assert "留下这行" not in str(server) and "最后一班" not in str(server)
    assert not panel.input.toPlainText() and not panel.session.quote
    assert preview(panel.preview)[0] == before
    w.rail.rows["world"].click()
    panel.input.setPlainText("接下来呢？")
    panel.send.click()
    wait(w)
    assert [m["role"] for m in server[1]["messages"]] == ["system", "user", "assistant", "user"]
    assert "第 1 次回应" in server[1]["messages"][2]["content"]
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
    assert len(panel.session.messages) == 4 and "雨停了" in panel.session.messages[0].content
    assert w.book.chapters == {1: text}


def test_switch_close_open_save_and_discard_preserve_the_right_project(workspace, tmp_path, monkeypatch):
    w = workspace
    root = tmp_path / "原作"
    begin(w, root)
    w.rail.rows["world"].click()
    w.pages["world"].editor.setPlainText("未保存设定")
    w.revision_panel.input.setPlainText("未保存讨论")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Cancel)
    w.host.navigation.setCurrentIndex(2)
    assert w.host.current is w and w.dirty
    assert not w.open_project(root) and not w.new_project(tmp_path / "空作品")
    assert not (tmp_path / "空作品").exists()
    close = QCloseEvent()
    w.host.closeEvent(close)
    assert not close.isAccepted()
    assert w.project.root == root.resolve()
    assert w.pages["world"].editor.toPlainText() == "未保存设定"
    with monkeypatch.context() as bad_disk:
        bad_disk.setattr(QMessageBox, "question", lambda *_: QMessageBox.Save)

        def fail(*_):
            raise PermissionError("不可写")

        bad_disk.setattr(novel_store, "_replace", fail)
        assert not w.can_leave() and not w.can_close()
        assert "不可写" in w.problem.text() and w.dirty
        assert "未保存设定" not in (root / FILENAME).read_text(encoding="utf-8")
        assert w.revision_panel.input.toPlainText() == "未保存讨论"
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Save)
    assert w.can_leave() and not w.dirty
    assert ProjectFile.open(root)[1].texts["world"] == "未保存设定"
    w.pages["world"].editor.setPlainText("此次放弃")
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

    def fail(config, messages, token):
        calls.append(messages)
        raise ValueError("模拟断网")

    monkeypatch.setattr(text_model, "complete", fail)
    panel = w.revision_panel
    panel.input.setPlainText("请帮我分析")
    panel.attach("不要丢失引用")
    panel.send.click()
    wait(w)
    assert len(calls) == 1 and "模拟断网" in w.problem.text()
    assert not panel.session.messages and panel.session.quote == "不要丢失引用"
    assert panel.input.toPlainText() == "请帮我分析" and panel.send.isEnabled()

    def empty(config, messages, token):
        from core.generation.novel import RequestRecord, Usage

        calls.append(messages)
        return text_model.Reply("", RequestRecord(messages, config.provider, "m", "", Usage(5, 4), "stop"))

    monkeypatch.setattr(text_model, "complete", empty)
    w.generate_button.click()
    wait(w)
    assert "未返回文字" in w.problem.text() and w.generate_button.isEnabled()
    assert len(calls) == 2 and "合计 9" in w.status._right.text()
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
        w.pages[stage].editor.setPlainText("手填的上游材料")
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
    assert w.chapter_page.chapter.isEnabled() and not w.pages["characters"].editor.isReadOnly()


def test_material_preview_edit_quote_save_and_plain_chapter(workspace, tmp_path, monkeypatch):
    from core.generation.novel import RequestRecord, Usage

    w = workspace
    root = tmp_path / "排版"
    begin(w, root)
    source = (
        "## 第 1 章 渡口\n\n**本章推进：**末班船停航。\n钟快了七分钟。\n\n"
        "- **目标：**回家\n- **阻力**：大雨\n\n| 人物 | 行动 |\n| --- | --- |\n| 甲 | 退票 |\n"
    )
    calls = []

    def reply(config, messages, token):
        calls.append(messages)
        text = source if len(calls) <= 4 else "# 第一章 渡口\n\n　　**雨停了。**\n"
        return text_model.Reply(text, RequestRecord(messages, config.provider, "m", "", Usage(), "stop"))

    monkeypatch.setattr(text_model, "complete", reply)
    for stage in MATERIALS:
        w.rail.rows[stage].click()
        page = w.pages[stage]
        assert page.editor.isVisible() and not page.tabs.isTabEnabled(0)
        w.generate_button.click()
        wait(w)
        assert page.preview.isVisible() and page.preview.isReadOnly()
        assert page.editor.toPlainText() == source == w.book.texts[stage]
        rendered = page.preview.toPlainText()
        assert "本章推进：末班船停航。\n钟快了七分钟。" in rendered and "**" not in rendered
        doc = page.preview.document()
        assert doc.begin().blockFormat().headingLevel() == 2
        assert doc.find("目标").charFormat().fontWeight() >= 600
        assert doc.find("回家").currentList() is not None
        assert doc.find("退票").currentTable() is not None
        assert page.preview.textCursor().position() == 0
        page.preview.setTextCursor(doc.find("目标：回家"))
        w.revision_panel.quote_button.click()
        assert w.revision_panel.session.quote == STAGES[stage] + "\n目标：回家"
        page.tabs.setCurrentWidget(page.editor)
        assert page.editor.isVisible() and not page.editor.isReadOnly()
        page.editor.moveCursor(QTextCursor.End)
        page.editor.insertPlainText("\n**修改：**风停了。\n")
        changed = page.editor.toPlainText()
        page.tabs.setCurrentWidget(page.preview)
        assert "修改：风停了。" in page.preview.toPlainText()
        assert w.save()
        assert not w.dirty and w.saved.texts[stage] == changed
        page.tabs.setCurrentWidget(page.editor)
        page.tabs.setCurrentWidget(page.preview)
        assert not w.dirty
    assert w.open_project(root)
    assert all(w.pages[key].editor.toPlainText() == changed for key in MATERIALS)
    w.rail.rows["chapters"].click()
    assert w.chapter_page.tabs is None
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
    assert w.pages["world"].editor.isVisible() and not w.pages["world"].tabs.isTabEnabled(0)
    assert w.pages["world"].preview.document().isEmpty()


def test_preview_preserves_code_and_ignores_embedded_html(workspace):
    page = workspace.pages["world"]
    source = (
        "```markdown\n## 标题\n\n**目标：**回家\n\n"
        "示例 `**标签：**原文`\n\n<img src='file:///image.png'>\n```\n"
    )
    page.set_content(source)
    assert page.preview.toPlainText().startswith("标题\n目标：回家")
    assert "**标签：**原文" in page.preview.toPlainText()
    assert "<img src=" in page.preview.toPlainText()
    assert page.editor.toPlainText() == source
