"""Persistent novel discussion panel and exact source selection."""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.common.cancellation import CancelToken
from core.generation import revision_chat as revisions
from core.generation.revision_index import update_index
from core.generation.story_ledger import source_hash
from core.gui import theme
from core.gui.task_runner import TaskRunner
from core.gui.widgets import Card, hint_label, primary_button, secondary_button
from core.gui.widgets.controls import VScrollArea
from core.localization import zh_field


def _plain(text, muted=False):
    label = hint_label("") if muted else QLabel()
    label.setTextFormat(Qt.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def _python_offset(text, qt_offset):
    """Qt cursors count UTF-16 code units, while the stored range counts Python characters."""
    return len(text.encode("utf-16-le")[:2 * qt_offset].decode("utf-16-le"))


class QuoteDialog(QDialog):
    def __init__(self, root, stage, preferred, parent):
        super().__init__(parent)
        self.root = root
        self.quote = None
        self.raw = self.value = ""
        self.setWindowTitle("引用生成结果")
        self.resize(725, 530)
        layout = QVBoxLayout(self)
        self.stage = QComboBox()
        for key, label in revisions.STAGES.items():
            self.stage.addItem(label, key)
        self.stage.setCurrentIndex(max(0, self.stage.findData(stage)))
        self.files = QComboBox()
        self.field = QComboBox()
        for widget, label in ((self.stage, "流程阶段"), (self.files, "生成结果"), (self.field, "文本字段")):
            widget.setAccessibleName(label)
            layout.addWidget(widget)
        layout.addWidget(hint_label("选中要修改的文字，再点「引用到会话」。"))
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        layout.addWidget(self.text, 1)
        self.note = _plain("", muted=True)
        layout.addWidget(self.note)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.confirm = buttons.addButton("引用到会话", QDialogButtonBox.AcceptRole)
        self.confirm.setEnabled(False)
        self.confirm.clicked.connect(self._accept_quote)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.stage.currentIndexChanged.connect(self._load_files)
        self.files.currentIndexChanged.connect(self._load_fields)
        self.field.currentIndexChanged.connect(self._load_text)
        self.text.selectionChanged.connect(
            lambda: self.confirm.setEnabled(self.text.textCursor().hasSelection()))
        self._load_files()
        preferred_index = self.files.findData(preferred)
        if preferred_index >= 0:
            self.files.setCurrentIndex(preferred_index)

    def _load_files(self):
        with QSignalBlocker(self.files):
            self.files.clear()
            for relative, stage in revisions.source_catalog(self.root).items():
                if stage == self.stage.currentData():
                    self.files.addItem(revisions.source_label(relative, stage), relative)
        self._load_fields()

    def _load_fields(self):
        relative = self.files.currentData()
        error = ""
        with QSignalBlocker(self.field):
            self.field.clear()
            if relative and relative.endswith(".json"):
                try:
                    path = revisions.LoreRepository(self.root).path(relative)
                    values = json.loads(path.read_text(encoding="utf-8"))
                    for key, value in revisions.fields(values):
                        if value.strip() and key:
                            label = " › ".join(zh_field(p) if isinstance(p, str) else str(p + 1) for p in key)
                            self.field.addItem(label, key)
                except (OSError, ValueError) as exc:
                    error = str(exc)
        self.field.setVisible(bool(relative and relative.endswith(".json")))
        self._load_text()
        if error:
            self.note.setText(error)

    def _load_text(self):
        self.raw = self.value = ""
        relative = self.files.currentData()
        if not relative:
            self.note.setText("此阶段还没有可引用的生成结果。")
        elif relative.endswith(".json") and self.field.currentIndex() < 0:
            self.note.setText("这个结果没有可引用的文本字段。")
        else:
            try:
                self.raw, self.value = revisions.source_text(self.root, relative, self.field.currentData())
                self.note.setText("")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.note.setText(str(exc))
        self.text.setPlainText(self.value)
        self.confirm.setEnabled(False)

    def _accept_quote(self):
        cursor = self.text.textCursor()
        try:
            self.quote = revisions.make_quote(
                self.root, self.files.currentData(), self.field.currentData(),
                _python_offset(self.value, cursor.selectionStart()),
                _python_offset(self.value, cursor.selectionEnd()),
                version=source_hash(self.raw),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.note.setText(str(exc))
            return
        self.accept()


class RevisionPanel(QWidget):
    artifacts_changed = Signal()

    def __init__(self, get_model, get_context, can_apply, parent=None):
        super().__init__(parent)
        self.get_model = get_model
        self.get_context = get_context
        self.direct_quote = lambda: None
        self.can_apply = can_apply
        self.store = None
        self.session = None
        self.runner = TaskRunner()
        self._index_runner = TaskRunner()
        self._index_pending = False
        self._index_timer = QTimer(self, singleShot=True, interval=350)
        self._index_timer.timeout.connect(self._refresh_index)
        self._writing = False
        self._durable = False
        self._cancellable = False
        self._selected = set()
        self._save_timer = QTimer(self, singleShot=True, interval=350)
        self._save_timer.timeout.connect(self.flush)

        self.setMinimumWidth(278)
        self.setObjectName("RevisionPanel")
        self.setAttribute(Qt.WA_StyledBackground)
        self.setStyleSheet(
            f"QWidget#RevisionPanel {{ background: {theme.CANVAS}; border-left: 1px solid {theme.LINE}; }}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 11, 12, 12)
        layout.setSpacing(9)
        head = QHBoxLayout()
        heading = QLabel("与 AI 讨论")
        heading.setObjectName("CardTitle")
        head.addWidget(heading, 1)
        self.new_button = secondary_button("新会话")
        self.new_button.clicked.connect(self._new)
        head.addWidget(self.new_button)
        layout.addLayout(head)
        self.history = QComboBox()
        self.history.setAccessibleName("会话记录")
        self.history.currentIndexChanged.connect(self._select_session)
        layout.addWidget(self.history)

        self.scroll = VScrollArea()
        transcript = QWidget()
        self.messages = QVBoxLayout(transcript)
        self.messages.setContentsMargins(0, 2, 3, 2)
        self.messages.setAlignment(Qt.AlignTop)
        self.scroll.setWidget(transcript)
        layout.addWidget(self.scroll, 1)
        self.notice = _plain("", muted=True)
        self.notice.hide()
        layout.addWidget(self.notice)
        self.index_notice = _plain("", muted=True)
        self.index_notice.hide()
        layout.addWidget(self.index_notice)

        row = QHBoxLayout()
        self.quote_button = secondary_button("引用选段")
        self.quote_button.clicked.connect(self.pick_quote)
        row.addWidget(self.quote_button)
        self.scope = _plain("", muted=True)
        row.addWidget(self.scope, 1)
        self.remove = secondary_button("×")
        self.remove.setAccessibleName("移除引用")
        self.remove.clicked.connect(lambda: self.attach(None))
        row.addWidget(self.remove)
        layout.addLayout(row)
        self.input = QPlainTextEdit()
        self.input.setPlaceholderText("说说你想怎么改…")
        self.input.setAccessibleName("消息")
        self.input.setFixedHeight(70)
        self.input.textChanged.connect(self._draft_changed)
        layout.addWidget(self.input)
        actions = QHBoxLayout()
        self.apply_button = secondary_button("应用所选")
        self.apply_button.clicked.connect(self._apply)
        self.stop = secondary_button("停止")
        self.stop.clicked.connect(self.runner.cancel_current)
        self.send = primary_button("发送")
        self.send.clicked.connect(self._send)
        actions.addWidget(self.apply_button)
        actions.addStretch(1)
        actions.addWidget(self.stop)
        actions.addWidget(self.send)
        layout.addLayout(actions)
        self._render()

    def set_project(self, root):
        root = Path(root).resolve()
        if self.store and self.store.root == root:
            return True
        if not self.flush():
            return False
        self._index_runner.cancel_current()
        self.index_notice.hide()
        self.store = revisions.ConversationStore(root)
        self.session = None
        self._selected.clear()
        self._notice("")
        try:
            data = self.store.load()
            self.session = next((s for s in data["sessions"] if s["id"] == data["active"]), None)
            if self.session:
                self.store.reconcile(self.session)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._notice(f"无法读取会话记录：{exc}")
        self._render(reload_input=True)
        self.queue_index()
        return True

    def queue_index(self):
        if self.store:
            self._index_timer.start()

    def _refresh_index(self):
        if self._index_runner.busy:
            self._index_pending = True
            return
        root = self.store.root
        if not (root / "story").is_dir():
            self.index_notice.hide()
            return
        token = CancelToken()
        self.index_notice.setText("正在后台更新上下文索引…")
        self.index_notice.show()

        def finish(status):
            if self.store.root == root:
                self.index_notice.setText(status)
                self.index_notice.setVisible(status != "语义索引已就绪")

        def reschedule():
            if self._index_pending:
                self._index_pending = False
                self.queue_index()

        self._index_runner.run(lambda: update_index(root, token), cancel_token=token,
                               on_success=finish,
                               on_error=lambda _: finish("上下文索引更新失败，刷新作品可重试。"),
                               on_done=reschedule)

    def close_index(self):
        self._index_timer.stop()
        self._index_pending = False
        self._index_runner.cancel_current()

    def flush(self):
        self._save_timer.stop()
        if self.store and self.session and self._writing:
            try:
                self.store.save(self.session)
            except (OSError, ValueError, KeyError, TypeError, TimeoutError) as exc:
                self._notice(f"无法保存会话：{exc}")
                return False
            self._writing = False
        return True

    def _new_session(self):
        self.session = {"id": uuid4().hex, "title": "新会话", "messages": [],
                        "input": "", "quote": None, "drafts": []}
        self._selected.clear()

    def _new(self):
        if not self.flush():
            return
        self._new_session()
        self._writing = True
        self.flush()
        self._render(reload_input=True)
        self.input.setFocus()

    def _select_session(self, index):
        identity = self.history.itemData(index)
        if not identity or not self.flush():
            return
        try:
            self.session = next(s for s in self.store.load()["sessions"] if s["id"] == identity)
            self.store.reconcile(self.session)
            self._selected.clear()
            self._writing = True
            self.flush()
            self._render(reload_input=True)
        except (OSError, ValueError, KeyError, StopIteration) as exc:
            self._notice(f"无法打开会话：{exc}")

    def pick_quote(self):
        if not self.store:
            return
        if quote := self.direct_quote():
            self.attach(quote)
            return
        stage, preferred = self.get_context()
        dialog = QuoteDialog(self.store.root, stage, preferred, self)
        if dialog.exec() == QDialog.Accepted:
            self.attach(dialog.quote)
        dialog.deleteLater()

    def attach(self, quote):
        if not self.session:
            self._new_session()
        self.session["quote"] = quote
        self._writing = True
        self.flush()
        self._render()
        self.input.setFocus()

    def _draft_changed(self):
        if not self.store:
            return
        if not self.session:
            self._new_session()
        self.session["input"] = self.input.toPlainText()
        self._writing = True
        self._save_timer.start()
        self._buttons()

    def _notice(self, message):
        self.notice.setText(message)
        self.notice.setVisible(bool(message))

    def _buttons(self):
        busy = self.runner.busy
        self.stop.setVisible(busy)
        self.stop.setEnabled(busy and self._cancellable)
        self.send.setEnabled(bool(self.store and self.input.toPlainText().strip()) and not busy)
        self.history.setEnabled(not busy)
        self.new_button.setEnabled(self.store is not None and not busy)
        self.apply_button.setVisible(bool(self._selected))
        self.apply_button.setEnabled(bool(self._selected) and not busy)

    def _render(self, reload_input=False):
        if reload_input:
            with QSignalBlocker(self.input):
                self.input.setPlainText(self.session["input"] if self.session else "")
        with QSignalBlocker(self.history):
            self.history.clear()
            self.history.addItem("会话记录")
            if self.store:
                try:
                    for session in self.store.load()["sessions"]:
                        self.history.addItem(session["title"], session["id"])
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            if self.session:
                self.history.setCurrentIndex(max(0, self.history.findData(self.session["id"])))
        quote = self.session.get("quote") if self.session else None
        self.scope.setText(revisions.source_label(quote["file"], quote["stage"]) if quote else "")
        self.remove.setVisible(bool(quote))

        bar = self.scroll.verticalScrollBar()
        position = bar.value()
        while self.messages.count():
            item = self.messages.takeAt(0)
            widget = item.widget()
            widget.hide()
            widget.deleteLater()
        if not self.session or not self.session["messages"]:
            self.messages.addWidget(hint_label("引用已生成的内容，和 AI 讨论如何修改。"))
        if self.session:
            for message in self.session["messages"]:
                user = message["role"] == "user"
                author = _plain("你" if user else "AI", muted=True)
                body = _plain(message["text"])
                if user:
                    author.setAlignment(Qt.AlignRight)
                    body.setStyleSheet(
                        f"background: {theme.ACCENT_TINT}; border-radius: 5px; padding: 7px;")
                self.messages.addWidget(author)
                self.messages.addWidget(body)
            for draft in self.session["drafts"]:
                self.messages.addWidget(self._draft_card(draft))
        self.scroll.sync_content_height()
        QTimer.singleShot(0, lambda: bar.setValue(position))
        self._buttons()

    def _draft_card(self, draft):
        quote = draft["quote"]
        title = "关联改稿" if draft.get("related") else "改稿预览"
        card = Card(title)
        card.body.addWidget(_plain(revisions.source_label(quote["file"], quote["stage"]), muted=True))
        if draft["reason"]:
            card.body.addWidget(_plain(draft["reason"], muted=True))
        details = _plain("原文\n" + quote["original"] + "\n\n改稿\n" + draft["replacement"])
        details.hide()
        preview = secondary_button("对照原文")
        preview.setCheckable(True)
        preview.toggled.connect(details.setVisible)
        card.body.addWidget(preview)
        card.body.addWidget(details)
        if draft.get("receipt"):
            undo = secondary_button("撤销应用")
            undo.clicked.connect(lambda: self._undo(draft["receipt"]))
            card.body.addWidget(undo)
        else:
            selection = QCheckBox("选中此改稿")
            try:
                raw, _ = revisions.source_text(self.store.root, quote["file"], quote["field"])
                valid = quote["version"] == source_hash(raw)
            except (OSError, KeyError, IndexError, TypeError, ValueError):
                valid = False
            if not valid:
                self._selected.discard(draft["id"])
                selection.setEnabled(False)
                selection.setToolTip("原文已变化，请重新引用。")
            selection.setChecked(draft["id"] in self._selected)
            selection.toggled.connect(lambda checked: self._select_draft(draft["id"], checked))
            card.body.addWidget(selection)
        return card

    def _select_draft(self, identity, checked):
        if checked:
            self._selected.add(identity)
        else:
            self._selected.discard(identity)
        self._buttons()

    def _run(self, work, success, label, *, cancellable=True, durable=False, retry=None):
        if self.runner.busy:
            return
        token = CancelToken()
        self._cancellable = cancellable
        self._durable = durable
        self._notice(label)

        def failed(message):
            if retry:
                retry()
            self._notice(message)

        self.runner.run(
            lambda: work(token),
            cancel_token=token,
            on_success=success,
            on_error=lambda exc: failed(str(exc)),
            on_cancelled=lambda: failed("已停止。可以重试。"),
            on_done=self._buttons,
        )
        self._buttons()

    def _save_result(self, store, session, notice=""):
        if self.store.root == store.root and self.session and self.session["id"] == session["id"]:
            if self.session is not session:
                session["input"] = self.session["input"]
                session["quote"] = self.session.get("quote")
                self.session = session
            self._writing = True
            if self.flush():
                self._notice(notice)
            self._render()
            return
        try:
            store.save(session)
        except (OSError, ValueError, TimeoutError) as exc:
            self._notice(f"无法保存原作品的会话：{exc}")

    def _send(self):
        request = self.input.toPlainText().strip()
        if not request or self.runner.busy or not self.session:
            return
        session, store, model = self.session, self.store, self.get_model()
        if not session["messages"]:
            session["title"] = request.splitlines()[0][:24]
        quote = deepcopy(session.get("quote"))
        message = {"role": "user", "text": request}
        if quote:
            message["context"] = request + "\n引用原文：" + quote["original"]
        added = not session["messages"] or session["messages"][-1] != message
        if added:
            session["messages"].append(message)
        turns = deepcopy(session["messages"])
        self._writing = True
        if not self.flush():
            if added:
                session["messages"].pop()
            return
        with QSignalBlocker(self.input):
            self.input.clear()
        session["input"] = ""
        self._writing = True
        self.flush()
        self._render()

        def retry():
            if not session["input"]:
                session["input"] = request
                if self.session is session:
                    with QSignalBlocker(self.input):
                        self.input.setPlainText(request)
            self._save_result(store, session)

        def success(result):
            text, drafts, notes = result
            session["messages"].append({"role": "assistant", "text": text})
            for index, draft in enumerate(drafts):
                draft["related"] = index > 0 or draft["quote"] != quote
            session["drafts"].extend(drafts)
            if self.session is session and drafts and not drafts[0]["related"]:
                self._selected.clear()
                self._selected.add(drafts[0]["id"])
            self._save_result(store, session, "\n".join(notes))
            if self.session is session:
                bar = self.scroll.verticalScrollBar()
                QTimer.singleShot(0, lambda: bar.setValue(bar.maximum()))

        self._run(lambda token: revisions.request_revision(store.root, model, turns, quote, token),
                  success, "AI 正在讨论和生成关联改稿…", retry=retry)

    def _apply(self):
        if not self.session or self.runner.busy or not self.can_apply():
            return
        store, session = self.store, self.session
        drafts = [draft for draft in session["drafts"] if draft["id"] in self._selected and not draft.get("receipt")]

        def success(receipt):
            for draft in drafts:
                draft["receipt"] = receipt
                self._selected.discard(draft["id"])
            # Leave other independent selections usable even when they share a file.
            for draft in session["drafts"]:
                if not draft.get("receipt"):
                    try:
                        draft["quote"] = revisions.rebase_quote(store.root, draft["quote"], drafts, receipt)
                    except (OSError, KeyError, IndexError, TypeError, ValueError):
                        pass
            if session.get("quote"):
                try:
                    session["quote"] = revisions.rebase_quote(
                        store.root, session["quote"], drafts, receipt, follow_replacement=True)
                except (OSError, KeyError, IndexError, TypeError, ValueError):
                    pass
            self._save_result(store, session, "改稿已应用")
            if self.store.root == store.root:
                self.artifacts_changed.emit()

        self._run(lambda token: revisions.apply_revisions(store.root, drafts, token), success,
                  "正在校验和保存改稿…", durable=True)

    def _undo(self, receipt):
        if self.runner.busy or not self.can_apply():
            return
        store, session = self.store, self.session

        def success(_):
            for draft in session["drafts"]:
                if draft.get("receipt") == receipt:
                    draft.pop("receipt")
            self._save_result(store, session, "已撤销改稿")
            if self.store.root == store.root:
                self.artifacts_changed.emit()

        self._run(lambda _: revisions.undo_revision(store.root, receipt), success,
                  "正在撤销…", cancellable=False, durable=True)

    @property
    def saving_artifact(self):
        return self.runner.busy and getattr(self, "_durable", False)
