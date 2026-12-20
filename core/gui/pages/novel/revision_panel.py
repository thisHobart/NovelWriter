"""作品内多轮讨论。引用是文本副本，讨论区没有写入稿件的接口。"""
from __future__ import annotations

import re
from math import ceil

from PySide6.QtCore import QMimeData, QPoint, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core.generation.discussion_access import AccessRequest
from core.generation.discussion_quote import turn_quote
from core.generation.novel import Conversation, DiscussionSource, DiscussionTurn, Message
from core.gui.pages.novel.content_page import REPLY_MARKDOWN, MaterialPreview, PromptDialog
from core.gui.widgets import primary_button, secondary_button


def _label(text: str, style: str = "") -> QLabel:
    label = QLabel()
    label.setObjectName(style)
    label.setTextFormat(Qt.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


class _Message(MaterialPreview):
    """按文档完整高度显示，纵向滚动交给整段会话。"""

    def __init__(self, text: str, style: str = "NovelReply") -> None:
        super().__init__("讨论消息")
        self.setObjectName(style)
        self.markdown = text if style == "NovelReply" else None
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        if style == "NovelReply":
            self.render_source(text)
        else:
            self.setPlainText(text)

    def _selected_markdown(self) -> str:
        cursor = self.textCursor()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        if start == 0 and end == self.document().characterCount() - 1:
            return self.markdown
        # 整段优先取原文，避免 Qt 导出时给长句插入换行。
        first = self.document().findBlock(start)
        last = self.document().findBlock(end - 1)
        if start == first.position() and end >= last.position() + last.length() - 1:
            lines = self.markdown.splitlines()
            indexes = [i for i, line in enumerate(lines) if line.strip()]
            if len(indexes) == self.document().blockCount():
                selected = "\n".join(lines[indexes[first.blockNumber()]:indexes[last.blockNumber()] + 1])
                preview = MaterialPreview("选段")
                preview.render_source(selected)
                if preview.toPlainText() == cursor.selection().toPlainText().strip("\n"):
                    return selected
        markdown = cursor.selection().toMarkdown().rstrip("\n")
        if start > first.position() and first.textList():
            markdown = re.sub(r"^ *(?:[-*+] |\d+[.)] )", "", markdown)
        # 部分 Qt 版本会把同一段内选中的粗体导出成纯文本。仅在格式确实丢失时补回。
        plain = cursor.selectedText()
        if (first == last and not first.blockFormat().headingLevel() and plain
                and markdown.endswith(plain) and (markdown == plain or first.textList())):
            piece = QTextCursor(cursor)
            parts = []
            it = first.begin()
            while not it.atEnd():
                fragment = it.fragment()
                it += 1
                left = max(start, fragment.position())
                right = min(end, fragment.position() + fragment.length())
                if left >= right:
                    continue
                piece.setPosition(left)
                piece.setPosition(right, QTextCursor.KeepAnchor)
                text = piece.selectedText()
                if fragment.charFormat().fontWeight() >= QFont.Bold and text.strip():
                    text = text.replace(text.strip(), f"**{text.strip()}**", 1)
                parts.append(text)
            markdown = markdown[:-len(plain)] + "".join(parts)
        return markdown

    def createMimeDataFromSelection(self) -> QMimeData:
        data = super().createMimeDataFromSelection()
        if self.markdown is not None and self.textCursor().hasSelection():
            # Qt 延迟创建剪贴板格式，先读取文本再附加原文。
            data.text()
            data.setData(REPLY_MARKDOWN, self._selected_markdown().encode("utf-8"))
        return data

    def fit_width(self, width: int) -> None:
        self.ensurePolished()
        self.setFixedWidth(width)
        document = self.document()
        margins = self.contentsMargins()
        available = max(1, width - margins.left() - margins.right())
        document.setTextWidth(available)
        size = document.size()
        extra = self.horizontalScrollBar().sizeHint().height() if size.width() > available else 0
        self.setFixedHeight(ceil(size.height()) + margins.top() + margins.bottom() + extra)

    def wheelEvent(self, event) -> None:
        event.ignore()


class _History(QScrollArea):
    def __init__(self) -> None:
        super().__init__()
        self.setFrameShape(QScrollArea.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        transcript = QWidget()
        transcript.setObjectName("DiscussionHistory")
        self.messages = QVBoxLayout(transcript)
        self.messages.setContentsMargins(0, 4, 5, 4)
        self.messages.setAlignment(Qt.AlignTop)
        self.messages.setSpacing(8)
        self.setWidget(transcript)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.reflow()

    def reflow(self, *, latest: bool = False) -> None:
        bar = self.verticalScrollBar()
        bottom = latest or bar.value() == bar.maximum()
        width = self.viewport().width()
        margins = self.messages.contentsMargins()
        inner_width = width - margins.left() - margins.right()
        if inner_width <= 0:
            return
        # 分隔栏拖动前记录屏幕顶部的原文位置，换行后恢复到同一个字。
        anchor = None
        for i in range(self.messages.count()):
            item = self.messages.itemAt(i).widget()
            if isinstance(item, _Message):
                if not bottom and anchor is None and item.geometry().bottom() >= bar.value():
                    point = QPoint(0, bar.value() - item.y() - item.contentsMargins().top())
                    cursor = item.cursorForPosition(point)
                    offset = bar.value() - item.y() - item.cursorRect(cursor).top()
                    anchor = item, cursor, offset
                item.fit_width(inner_width)
            elif isinstance(item, QLabel):
                item.setFixedHeight(item.heightForWidth(inner_width))
        self.messages.invalidate()
        self.widget().resize(width, self.messages.sizeHint().height())
        self.messages.activate()
        if bottom:
            bar.setValue(bar.maximum())
        elif anchor:
            item, cursor, offset = anchor
            bar.setValue(item.y() + item.cursorRect(cursor).top() + offset)

    def resize_tail(self, label: QLabel) -> None:
        """进度只改变末行高度，避免重复排版整段会话或打断向上阅读。"""
        bar = self.verticalScrollBar()
        bottom = bar.value() == bar.maximum()
        width = self.viewport().width()
        margins = self.messages.contentsMargins()
        label.setFixedHeight(label.heightForWidth(max(1, width - margins.left() - margins.right())))
        self.messages.invalidate()
        self.widget().resize(width, self.messages.sizeHint().height())
        self.messages.activate()
        if bottom:
            bar.setValue(bar.maximum())


class RevisionPanel(QWidget):
    changed = Signal()
    quote_requested = Signal()
    send_requested = Signal()
    preview_requested = Signal()
    access_decided = Signal(object, str)

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumWidth(278)
        self.setMaximumWidth(520)
        self.setObjectName("RevisionPanel")
        self.setAttribute(Qt.WA_StyledBackground)
        self._busy = False
        self.access_request: AccessRequest | None = None
        self._pending_turn: DiscussionTurn | None = None
        self._lookups: list[str] = []
        # 提示跟随对应回复，只在本次打开作品期间显示。
        self._feedback: dict[int, tuple[str, str]] = {}
        self.sessions = [Conversation()]
        self.session = self.sessions[0]
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)

        head = QHBoxLayout()
        head.addWidget(_label("与 AI 讨论", "CardTitle"), 1)
        self.new_button = secondary_button("新会话", "plus")
        self.new_button.clicked.connect(self._new)
        head.addWidget(self.new_button)
        layout.addLayout(head)
        self.history = QComboBox()
        self.history.setAccessibleName("会话记录")
        self.history.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.history.currentIndexChanged.connect(self._select)
        layout.addWidget(self.history)

        self.target = _label("", "Secondary")
        layout.addWidget(self.target)
        self.allow_tools = QCheckBox("允许 AI 查阅当前作品")
        self.allow_tools.setToolTip("每轮附带作品参数、标题目录、会话和引用。\n"
                                    "开启后 AI 可按需查阅全书，改写正文时可读取文笔风格。\n"
                                    "关闭后附带当前页，正文页另含本章规划。\n"
                                    "需要更多原文时，AI 会先申请本轮查阅。")
        layout.addWidget(self.allow_tools)

        self.scroll = _History()
        self.messages = self.scroll.messages
        layout.addWidget(self.scroll, 1)
        self.progress = _label("", "NovelProgress")
        self.progress.setParent(self.scroll.widget())
        self.progress.setAccessibleName("本轮讨论进度")
        self.progress.hide()

        self.scope = _label("", "NovelQuote")
        layout.addWidget(self.scope)
        actions = QHBoxLayout()
        self.quote_button = secondary_button("引用选段")
        self.quote_button.setFocusPolicy(Qt.NoFocus)
        self.quote_button.clicked.connect(self.quote_requested)
        self.remove = secondary_button("移除引用")
        self.remove.clicked.connect(lambda: self.attach(""))
        actions.addWidget(self.quote_button)
        actions.addStretch()
        actions.addWidget(self.remove)
        layout.addLayout(actions)
        self.issue = _label("", "FormError")
        self.issue.hide()
        layout.addWidget(self.issue)
        self.input = QPlainTextEdit()
        self.input.setObjectName("NovelChatInput")
        self.input.setAccessibleName("讨论内容")
        self.input.setPlaceholderText("输入问题，和 AI 讨论…")
        self.input.setFixedHeight(94)
        self.input.setTabChangesFocus(True)
        self.input.textChanged.connect(self._draft_changed)
        layout.addWidget(self.input)
        self.access_options = QWidget()
        options = QVBoxLayout(self.access_options)
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(8)
        options.addWidget(_label("仅本轮可查阅提问时的全书，含未保存稿。", "Secondary"))
        self.approve_access = primary_button("允许本轮查阅")
        self.decline_access = secondary_button("仅依据现有资料回答")
        self.cancel_access = secondary_button("取消")
        self.cancel_access.setAccessibleName("取消本轮讨论")
        for button, decision in ((self.approve_access, "allowed"), (self.decline_access, "declined"),
                                 (self.cancel_access, "cancelled")):
            button.clicked.connect(lambda checked=False, value=decision:
                                   self.access_decided.emit(self.access_request, value))
        for button in (self.approve_access, self.decline_access):
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            options.addWidget(button)
        layout.addWidget(self.access_options)
        row = QHBoxLayout()
        self.preview = secondary_button("查看提示词")
        self.preview.clicked.connect(self.preview_requested)
        row.addWidget(self.preview)
        row.addStretch()
        row.addWidget(self.cancel_access)
        self.send = primary_button("发送")
        self.send.clicked.connect(self.send_requested)
        row.addWidget(self.send)
        layout.addLayout(row)
        self.set_sessions(self.sessions)

    def set_sessions(self, sessions: list[Conversation]) -> None:
        self._pending_turn = None
        self._feedback.clear()
        self._lookups.clear()
        self.set_progress("")
        self.access_request = None
        self.sessions = sessions
        self.session = sessions[0]
        self.set_busy(False)
        self._render()

    def set_target(self, target: str) -> None:
        self.target.setText(f"当前讨论 · {target}")

    def set_progress(self, text: str) -> None:
        summary = self._lookup_summary()
        self.progress.setText(f"{summary}\n{text}" if text and summary else text)
        if not text:
            self.progress.hide()
        elif not self.progress.isHidden():
            self.scroll.resize_tail(self.progress)

    def lookup_finished(self, outcome: str) -> None:
        if self._pending_turn is not None:
            self._lookups.append(outcome)
            self.set_progress("已收到查阅结果，继续思考…")

    def _lookup_summary(self) -> str:
        # 查阅通常快于一次重绘。保留最近的结果，避免后一个动作抹掉前一个。
        recent = self._lookups[-3:]
        if len(self._lookups) > len(recent):
            recent.insert(0, f"最近 3 条查阅结果（共 {len(self._lookups)} 条）")
        return "\n".join(recent)

    @property
    def pending_reply(self) -> Message | None:
        if self._pending_turn is not None:
            index = self._pending_turn.message_index + 1
            if index < len(self.session.messages):
                return self.session.messages[index]
        return None

    def _new(self) -> None:
        if self._busy:
            return
        if self.session.messages or self.session.draft or self.session.quote:
            self.sessions.insert(0, Conversation())
            self._select(0)
            self.changed.emit()
        self.input.setFocus()

    def _select(self, index: int) -> None:
        if self._busy:
            return
        if 0 <= index < len(self.sessions):
            self.session = self.sessions[index]
            self._render()

    def _draft_changed(self) -> None:
        self.issue.hide()
        self.session.draft = self.input.toPlainText()
        self._buttons()
        self.changed.emit()

    def attach(self, text: str, source: DiscussionSource | None = None) -> None:
        self.session.quote = text
        self.session.quote_source = source
        self._show_quote()
        self.changed.emit()
        self.input.setFocus()

    def _show_quote(self) -> None:
        quote = self.session.quote if self._pending_turn is None else ""
        excerpt = " ".join(quote.split())
        self.scope.setText(excerpt[:54] + ("…" if len(excerpt) > 54 else ""))
        self.scope.setVisible(bool(quote))
        self.remove.setVisible(bool(quote))

    def accept_reply(self, question: str, answer: str, turn: DiscussionTurn) -> None:
        if self._pending_turn is not None:
            self.finish_pending(answer, turn)
            return
        if not self.session.messages:
            self.session.title = question.strip().splitlines()[0][:24]
        self.session.turns.append(turn)
        self.session.messages.extend([Message("user", question), Message("assistant", answer)])
        self._render()
        self.changed.emit()

    def begin_pending(self, turn: DiscussionTurn) -> None:
        # 问题先显示在会话里。收到答复前保存作品，仍可从草稿和引用恢复。
        self._pending_turn = turn
        self._lookups.clear()
        self.set_progress("正在思考…")
        self._render()

    def _store_reply(self, answer: str, turn: DiscussionTurn) -> None:
        session = self.session
        if self.pending_reply is None:
            if not session.messages:
                session.title = session.draft.strip().splitlines()[0][:24]
            session.turns.append(turn)
            session.messages.extend([Message("user", session.draft), Message("assistant", answer)])
            session.draft = session.quote = ""
            session.quote_source = None
        else:
            session.messages[turn.message_index + 1] = Message("assistant", answer)
            session.turns[-1] = turn
        self._pending_turn = turn

    def offer_access(self, request: AccessRequest, turn: DiscussionTurn) -> None:
        # 保存作品时只保留有据可查的答复。授权按钮和发送时的快照只在本次打开期间有效。
        if self._pending_turn is None:
            return
        self.access_request = request
        self._store_reply(request.limited_answer, turn)
        self.set_progress("等待你决定是否允许本轮查阅")
        self._render()
        self.changed.emit()

    def clear_access(self) -> None:
        self.access_request = None
        self._render()

    def finish_pending(self, answer: str, turn: DiscussionTurn | None = None,
                       *, status: str = "回复完成") -> None:
        if self._pending_turn is None:
            return
        self._store_reply(answer, turn or self._pending_turn)
        self._feedback[id(self.pending_reply)] = (status, self._lookup_summary())
        self.access_request = None
        self._pending_turn = None
        self._lookups.clear()
        self.set_progress("")
        self._render()
        self.changed.emit()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy or self.access_request is not None
        self.input.setReadOnly(self._busy)
        for button in (self.new_button, self.history, self.quote_button, self.remove, self.allow_tools):
            button.setEnabled(not self._busy)
        self.access_options.setEnabled(not busy)
        self.cancel_access.setEnabled(not busy)
        self._buttons()

    def _buttons(self) -> None:
        has_question = bool(self.session.draft.strip())
        self.send.setEnabled(has_question and not self._busy and self._pending_turn is None)

    def _render(self) -> None:
        self.issue.hide()
        waiting = self.access_request is not None
        self.access_options.setVisible(waiting)
        self.cancel_access.setVisible(waiting)
        for widget in (self.input, self.quote_button, self.preview, self.send):
            widget.setVisible(not waiting)
        with QSignalBlocker(self.input):
            self.input.setPlainText(self.session.draft if self._pending_turn is None else "")
        with QSignalBlocker(self.history):
            self.history.clear()
            for i, session in enumerate(self.sessions):
                title = session.title if session.messages else session.draft.strip()[:24] or session.title
                self.history.addItem(title.replace("\n", " "))
                if session is self.session:
                    self.history.setCurrentIndex(i)
        self._show_quote()
        while self.messages.count():
            old = self.messages.takeAt(0).widget()
            old.hide()
            if old is not self.progress:
                old.deleteLater()
        by_index = {turn.message_index: turn for turn in self.session.turns}
        messages = self.session.messages
        if self._pending_turn is not None and self.pending_reply is None:
            by_index[self._pending_turn.message_index] = self._pending_turn
            messages = [*messages, Message("user", self.session.draft)]
        if not messages:
            self.messages.addWidget(_label("直接提问，或在中间选中文字后引用。", "Secondary"))
        for index, msg in enumerate(messages):
            user = msg.role == "user"
            turn = by_index.get(index)
            name = "你" if user else "AI"
            status, summary = self._feedback.get(id(msg), ("", ""))
            if status:
                name += " · " + status
            if turn:
                name += " · " + DiscussionSource(turn.stage, turn.chapter).label
            author = _label(name, "Secondary")
            if user:
                author.setAlignment(Qt.AlignRight)
            self.messages.addWidget(author)
            if summary:
                self.messages.addWidget(_label(summary, "NovelLookup"))
            if turn and turn.quote:
                self.messages.addWidget(_Message(turn.quote, "NovelQuote"))
            # 回填原文单独按纯文本显示，其前后的解释仍按 Markdown 排版。
            prior = by_index.get(index - 3) if not user else None
            quote = turn_quote(prior) if prior and prior.quote else None
            if quote and quote.passage in msg.content:
                before, passage, after = msg.content.partition(quote.passage)
                if before.strip():
                    self.messages.addWidget(_Message(before))
                self.messages.addWidget(_Message(passage, "NovelQuote"))
                if after.strip():
                    self.messages.addWidget(_Message(after))
            else:
                self.messages.addWidget(_Message(msg.content, "NovelUserMessage" if user else "NovelReply"))
            if msg is self.pending_reply and self.access_request:
                request = self.access_request
                self.messages.addWidget(_label("建议补充查阅", "CardTitle"))
                self.messages.addWidget(_Message(f"{request.materials}\n{request.reason}", "NovelQuote"))
                continue
            previous = by_index.get(index - 1)
            if not user:
                actions = QWidget()
                row = QHBoxLayout(actions)
                row.setContentsMargins(0, 0, 0, 0)
                copy = secondary_button("复制整条原文")
                copy.setToolTip("复制整条回复的 Markdown 原文")
                copy.clicked.connect(lambda checked=False, text=msg.content: QApplication.clipboard().setText(text))
                row.addWidget(copy)
                if previous and previous.sources:
                    sources = secondary_button(f"来源 · {len(previous.sources)}")
                    sources.clicked.connect(lambda checked=False, turn=previous: self._show_sources(turn))
                    row.addWidget(sources)
                row.addStretch()
                self.messages.addWidget(actions)
        if self._pending_turn is not None:
            if self.pending_reply is None:
                self.messages.addWidget(_label("AI", "Secondary"))
            self.messages.addWidget(self.progress)
            self.progress.show()
        self.scroll.reflow(latest=True)
        QTimer.singleShot(0, self, lambda: self.scroll.reflow(latest=True))
        self._buttons()

    def _show_sources(self, turn: DiscussionTurn) -> None:
        text = "\n".join(source.label for source in turn.sources)
        dialog = PromptDialog("讨论来源", "本轮提供给模型的原文位置", (), self, text=text)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
