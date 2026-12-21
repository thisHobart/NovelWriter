"""从本机 HTTP 分片到 Qt 控件、保存重开的端到端回归。"""
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise
from threading import Event, Thread
from types import SimpleNamespace

import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from openai import AsyncOpenAI
from PySide6.QtCore import QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QTextEdit

from core.common import api_providers as api
from core.common.cancellation import CancelToken
from core.generation import direct_context
from core.generation.novel import MATERIALS, DiscussionTurn, Message
from core.generation.novel_store import FILENAME, ProjectFile
from core.generation.streaming import SearchProgress, StreamEvent
from core.gui import theme
from core.gui.main_window import MainWindow
from core.gui.pages.novel.stream import REFRESH_MS, StreamRelay


def until(check, timeout=5):
    deadline = time.monotonic() + timeout
    while not check() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    assert check()


def assert_layout(panel):
    QApplication.processEvents()
    items = [panel.messages.itemAt(i).widget() for i in range(panel.messages.count())]
    visible = [widget for widget in items if widget.isVisible()]
    assert all(a.geometry().bottom() < b.y() for a, b in pairwise(visible))
    assert visible[-1].geometry().bottom() < panel.scroll.widget().height()
    assert all(b.verticalScrollBar().maximum() == 0 for b in visible if isinstance(b, QTextEdit))


@pytest.fixture
def local(tmp_path, monkeypatch):
    scripts, requests = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            script = scripts[len(requests)]
            requests.append(request)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for item in script:
                    if isinstance(item, Event):
                        if not item.wait(10):
                            return
                        continue
                    if item is None:
                        return  # 在结束标记前断开连接
                    choice = item if isinstance(item, dict) else {"delta": {"content": item}}
                    data = {"model": "writer", "choices": [{"index": 0, **choice}]}
                    frame = json.dumps(data, ensure_ascii=False)
                    self.wfile.write(f"data: {frame}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(b'data: {"choices":[],"usage":{"total_tokens":9}}\n\ndata: [DONE]\n\n')
            except ConnectionError:
                pass  # 用户停止后，SDK 主动关闭连接。

    app = QApplication.instance() or QApplication([])
    monkeypatch.chdir(tmp_path)
    # 本文件专门验证流式界面。Agent 上下文链路由 test_direct_context.py 独立覆盖，
    # 这里让生成入口直接走流式基础请求，避免把两组请求协议混在同一组断言中。
    monkeypatch.setattr(direct_context, "direct_generate",
                        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("test fallback")))
    app.setStyleSheet(theme.build_qss())
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/v1"
        monkeypatch.setattr(api, "get_config", lambda provider: api.APIConfig(
            provider, url, "writer", "fake", api.PROTOCOL_CHAT))
        monkeypatch.setattr(api, "AsyncOpenAI", lambda **kw: AsyncOpenAI(
            **kw, http_client=httpx.AsyncClient(trust_env=False)))
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        window = MainWindow()
        window.resize(1280, 810)
        window.show()
        app.processEvents()
        w = window.novel
        assert w.new_project(tmp_path / "渡口")
        w.parameters_page.idea_edit.setPlainText("渡口拾到一封信。")
        assert w.save()
        try:
            yield SimpleNamespace(w=w, panel=w.revision_panel, scripts=scripts, requests=requests)
        finally:
            w.cancel_all()
            for script in scripts:
                for item in script:
                    if isinstance(item, Event):
                        item.set()
            until(lambda: not w.busy)
            window.hide()
            window.deleteLater()
            app.processEvents()
            app.sendPostedEvents(None, QEvent.DeferredDelete)
            server.shutdown()
            thread.join(3)


STOP = {"delta": {}, "finish_reason": "stop"}


def test_live_bubble_is_incremental_and_save_only_sees_the_draft(local, monkeypatch):
    w, panel = local.w, local.panel
    release, finish = Event(), Event()
    bulk = "雨打船篷。🍃\n" * 80
    local.scripts.append(["**暂存", release, *bulk, finish, "尾声**", STOP])
    panel.accept_reply("第一问", "往事\n\n" * 55 + "旧回答", DiscussionTurn(0, "world", None, ""))
    panel.input.setPlainText("这封信是谁写的？")
    panel.attach("来自选段的原话")
    QApplication.processEvents()
    previous = panel.scroll.findChild(QTextEdit, "NovelReply")
    old = list(panel.session.messages)
    renders = []
    monkeypatch.setattr(panel, "_render", lambda: renders.append(True))
    updates = []
    append = panel.append_pending_text

    def record(text):
        updates.append(text)
        append(text)

    monkeypatch.setattr(panel, "append_pending_text", record)
    panel.send.click()
    until(lambda: updates == ["**暂存"])
    bubble = panel._bubble
    assert bubble.isVisible() and bubble.toPlainText() == "**暂存" and bubble.markdown is None
    assert "暂存" not in w.status._state._text.text() and "正在接收" in w.status._state._text.text()
    bar = panel.scroll.verticalScrollBar()
    assert bar.value() == bar.maximum() > 0
    assert_layout(panel)
    w.window().resize(1200, 760)
    assert_layout(panel)
    assert bar.value() == bar.maximum()
    previous.setTextCursor(previous.document().find("往事"))
    bar.setValue(70)
    release.set()
    until(lambda: "".join(updates) == "**暂存" + bulk)
    assert len(updates) < len(bulk) // 5
    assert panel._bubble is bubble and bubble.toPlainText() == "".join(updates)
    assert bar.value() == 70 and previous.textCursor().selectedText() == "往事"
    assert not renders and panel.session.messages == old and len(panel.session.turns) == 1
    assert w.save() and not w.dirty
    saved = ProjectFile.open(w.project.root)[1].conversations[0]
    assert saved.messages == old and saved.draft == "这封信是谁写的？" and saved.quote == "来自选段的原话"
    assert "暂存" not in (w.project.root / FILENAME).read_text(encoding="utf-8")
    assert "暂存" not in repr(w._discussion_context(preview=True).messages)
    finish.set()
    until(lambda: not w.busy)
    assert not renders and previous.textCursor().selectedText() == "往事" and bar.value() == 70
    assert len(local.requests) == 1 and len(panel.session.turns) == 2
    final = "**暂存" + bulk + "尾声**"
    assert panel.session.messages == [*old, Message("user", saved.draft), Message("assistant", final)]
    assert panel._bubble is None and not panel.session.draft and not panel.session.quote
    assert_layout(panel)
    assert w.book.total_tokens == 9 and w.dirty
    assert w.save() and w.open_project(w.project.root) and panel.session.messages[-1].content == final


@pytest.mark.parametrize("outcome", ["cancel", "drop", "length", "content_filter"])
def test_unfinished_discussion_never_contaminates_the_next_turn(local, outcome):
    w, panel = local.w, local.panel
    release = Event()
    local.scripts.append(["未定内容", release, None if outcome == "drop" else
                          {"delta": {}, "finish_reason": outcome}])
    panel.input.setPlainText("再看一遍")
    panel.attach("请保留这句")
    panel.send.click()
    until(lambda: panel._bubble is not None and panel._bubble.toPlainText() == "未定内容")
    if outcome == "cancel":
        w.cancel_selected("chat")
    else:
        release.set()
    until(lambda: not w.busy)
    release.set()
    assert not panel.session.messages and not panel.session.turns and not w.book.last_discussion
    assert panel.input.toPlainText() == "再看一遍" and panel.session.quote == "请保留这句"
    assert panel.send.isEnabled() and panel._bubble is None and not panel.progress.isVisible()
    assert w.save() and "未定内容" not in (w.project.root / FILENAME).read_text(encoding="utf-8")
    local.scripts.append(["新回复", STOP])
    panel.send.click()
    until(lambda: not w.busy)
    assert len(local.requests) == 2 and "未定内容" not in repr(local.requests[1])
    assert panel.session.messages[-1].content == "新回复" and len(panel.session.messages) == 2


@pytest.mark.parametrize("stage", ["world", "chapters"])
def test_writing_and_chat_have_independent_previews(local, stage):
    w, panel = local.w, local.panel
    write, chat = Event(), Event()
    local.scripts.extend([["**临时稿**", write, "尾声", STOP], ["聊天片段", chat, STOP]])
    if stage == "chapters":
        for material in MATERIALS:
            w._set_material(material, "第 1 章 临行")
        assert w.save()
    w._navigate(stage)
    page = w.pages[stage]
    w.generate_button.click()
    until(lambda: page.stream_preview is not None)
    assert page.stream_preview.toPlainText() == "**临时稿**" and page.stream_preview.isReadOnly()
    assert page.editor.document().isEmpty() and not w.dirty
    page.stream_preview.selectAll()
    assert not page.selection()
    w._navigate("parameters")
    panel.input.setPlainText("有哪些线索？")
    panel.send.click()
    until(lambda: panel._bubble is not None and panel._bubble.toPlainText() == "聊天片段")
    assert "临时稿" not in repr(local.requests[1]) and w.runner.busy and w.chat_runner.busy
    assert w.save() and not w.dirty
    raw = (w.project.root / FILENAME).read_text(encoding="utf-8")
    assert "临时稿" not in raw and "聊天片段" not in raw
    w.cancel_selected("chat")
    until(lambda: not w.chat_runner.busy)
    assert w.runner.busy and page.stream_preview.toPlainText() == "**临时稿**"
    write.set()
    until(lambda: not w.busy)
    assert page.stream_preview is None and w.book.total_tokens == 9
    assert w.stage == "parameters" and not panel.session.messages
    if stage == "world":
        assert w.book.texts["world"] == "**临时稿**尾声"
    else:
        assert w.book.chapters == {1: "临时稿尾声"}
    assert page.editor.toPlainText() == "临时稿尾声"


def test_relay_flushes_while_model_pauses_and_coalesces_backlog(local):
    events = []
    token = CancelToken()
    relay = StreamRelay(local.w, token, events.append)
    relay.push(StreamEvent("text_delta", text="首"))
    QApplication.processEvents()
    assert [e.text for e in events] == ["首"]
    relay.push(StreamEvent("text_delta", text="次"))
    QApplication.processEvents()
    assert len(events) == 1
    QTest.qWait(REFRESH_MS + 35)
    assert [e.text for e in events] == ["首", "次"]
    for _ in range(10000):
        relay.push(StreamEvent("text_delta", text="字"))
    for i in range(1000):
        relay.push(StreamEvent("tool_call_delta", index=i % 2))
    relay.push(StreamEvent("tool_started", tool="search_work"))
    for i in range(500):
        relay.push(StreamEvent("tool_progress", search=SearchProgress(i, i, i, 20)))
    relay.flush()
    assert [e.kind for e in events[2:]] == ["text_delta", "tool_call_delta", "tool_started", "tool_progress"]
    assert events[2].text == "字" * 10000 and events[-1].search.documents == 499
    token.cancel()
    relay.push(StreamEvent("text_delta", text="迟到"))
    relay.close()
    QApplication.processEvents()
    assert len(events) == 6


@pytest.mark.parametrize("terminal", ["stream_completed", "stream_failed", "stream_cancelled"])
def test_terminal_event_seals_the_relay_before_queued_callbacks_run(local, terminal):
    events = []
    relay = StreamRelay(local.w, CancelToken(), events.append)
    relay.push(StreamEvent("text_delta", text="尚未刷新"))
    relay.push(StreamEvent(terminal))
    relay.push(StreamEvent("text_delta", text="迟到"))
    relay.push(StreamEvent("stream_completed"))
    relay.close()
    QApplication.processEvents()
    assert [e.kind for e in events] == (["text_delta", terminal] if terminal == "stream_completed"
                                         else [terminal])
    assert "迟到" not in repr(events)


def test_fast_lookup_remains_visible_until_the_reply_is_complete(local):
    w, panel = local.w, local.panel
    release = Event()
    read = {"type": "function", "index": 0, "id": "chapter", "function": {
        "name": "read_chapter", "arguments": '{"chapter":1}',
    }}
    local.scripts.extend([
        [{"delta": {"tool_calls": [read]}, "finish_reason": "tool_calls"}],
        ["是第一章。", release, STOP],
    ])
    w.chapter_page.editor.setPlainText("她第一次看见这条船。")
    panel.allow_tools.setChecked(True)
    panel.input.setPlainText("哪一章第一次提到船？")
    panel.send.click()
    until(lambda: panel._bubble is not None and panel._bubble.toPlainText() == "是第一章。")
    assert panel.progress.isVisible() and "已阅读章节正文" in panel.progress.text()
    assert "她第一次" not in panel.progress.text()
    release.set()
    until(lambda: not w.busy)
    assert not panel.progress.isVisible() and not panel.progress.text()
    assert panel.session.messages[-1].content == "是第一章。"
    assert "已阅读章节正文" not in repr(panel.session)


@pytest.mark.parametrize("cancel", [True, False])
def test_grant_search_and_save_during_the_followup(local, cancel):
    w, panel = local.w, local.panel
    release = Event()
    limited = "已有线索不足。"
    question = "有几处写到了铜牌？"
    request = json.dumps(dict(type="request_work_access", answer=limited, missing="相关段落",
                              materials="第 1 章", reason="需核实线索。"), ensure_ascii=False)
    search = {"type": "function", "index": 0, "id": "search", "function": {
        "name": "search_work", "arguments": '{"stage":"chapters","query":"铜牌"}',
    }}
    local.scripts.extend([
        [*request, STOP],
        ["我先找一找。", {"delta": {"tool_calls": [search]}, "finish_reason": "tool_calls"}],
        ["**查阅后的回答**", release, STOP],
    ])
    w.chapter_page.editor.setPlainText("铜牌 铜牌。\n" * 31)
    panel.input.setPlainText(question)
    panel.send.click()
    until(lambda: not w.busy)
    assert panel.access_request and not panel.session.messages and not panel.session.turns
    assert_layout(panel)
    assert panel.progress.isVisible() and "等待你决定" in panel.progress.text()
    assert panel.approve_access.isEnabled()
    assert w.save() and not w.dirty
    w.chapter_page.editor.setPlainText("作者已改稿")
    panel.approve_access.click()
    until(lambda: panel._bubble is not None and panel._bubble.toPlainText() == "**查阅后的回答**")
    assert "已搜索 1 份材料，找到 31 个匹配段落，本页返回 20 段" in panel.progress.text()
    assert panel.progress.isVisible() and len(local.requests) == 3
    assert_layout(panel)
    assert not panel.session.messages and not panel.session.turns
    assert w.save() and not w.dirty
    stored = ProjectFile.open(w.project.root)[1]
    assert stored.chapters[1] == "作者已改稿"
    assert limited in stored.conversations[0].messages[1].content
    assert all(word not in repr(stored) for word in ("我先找", "查阅后的回答", "request_work_access"))
    tool_messages = [m for m in local.requests[2]["messages"] if m["role"] == "tool"]
    assert len(tool_messages) == 1 and tool_messages[0]["tool_call_id"] == "search"
    data = json.loads(tool_messages[0]["content"])
    assert data["next_offset"] == 20 and len(data["matches"]) == 20
    if cancel:
        w.cancel_selected("chat")
    else:
        release.set()
    until(lambda: not w.busy)
    assert not panel.progress.isVisible() and len(panel.session.turns) == 1
    assert_layout(panel)
    assert len(panel.session.messages) == 2 and panel.session.messages[0].content == question
    answer = panel.session.messages[1].content
    if cancel:
        assert answer == stored.conversations[0].messages[1].content and w.book.last_discussion is None
        assert w.book.total_tokens == 18 and w.book.missing_usage == 1
    else:
        assert answer == "**查阅后的回答**" and w.book.last_discussion.attempted == 3
        assert w.book.total_tokens == 27 and w.book.missing_usage == 0
    assert w.save() and w.open_project(w.project.root)
    assert panel.session.messages[1].content == answer


@pytest.mark.parametrize("outcome", ["cancel", "drop", "length"])
def test_writing_discards_unfinished_preview(local, outcome):
    w = local.w
    release = Event()
    local.scripts.append(["未完稿", release, None if outcome == "drop" else
                          {"delta": {}, "finish_reason": outcome}])
    w._navigate("world")
    page = w.pages["world"]
    page.edit_button.click()
    w.generate_button.click()
    until(lambda: page.stream_preview is not None)
    assert page.stream_preview.toPlainText() == "未完稿" and not page.edit_button.isEnabled()
    if outcome == "cancel":
        w.cancel_selected("writing")
    else:
        release.set()
    until(lambda: not w.busy)
    assert page.stream_preview is None and page.edit_button.isChecked() and page.edit_button.isEnabled()
    assert page.source.isVisible() and not page.source.isReadOnly() and w.generate_button.isEnabled()
    assert page.editor.document().isEmpty() and not page.source.toPlainText()
    assert page.review_incomplete.isVisible() == (outcome == "length")
    assert not w.book.texts["world"] and len(local.requests) == 1
    assert w.save() and "未完稿" not in (w.project.root / FILENAME).read_text(encoding="utf-8")
    assert w.open_project(w.project.root) and not page._incomplete
