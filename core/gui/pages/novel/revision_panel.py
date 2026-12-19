"""作品内多轮讨论。引用是文本副本，讨论区没有写入稿件的接口。"""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.generation.novel import Conversation, DiscussionSource, DiscussionTurn, Message
from core.gui.pages.novel.content_page import PromptDialog
from core.gui.widgets import VScrollArea, primary_button, secondary_button


def _label(text: str, style: str = "") -> QLabel:
    label = QLabel()
    label.setObjectName(style)
    label.setTextFormat(Qt.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


class RevisionPanel(QWidget):
    changed = Signal()
    quote_requested = Signal()
    send_requested = Signal()
    preview_requested = Signal()
    trace_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumWidth(278)
        self.setMaximumWidth(520)
        self.setObjectName("RevisionPanel")
        self.setAttribute(Qt.WA_StyledBackground)
        self._busy = False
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
                                    "开启后附带选段前后文，AI 可按需查阅全书。\n"
                                    "关闭后附带当前页，正文页另含本章规划。")
        layout.addWidget(self.allow_tools)

        self.scroll = VScrollArea()
        transcript = QWidget()
        transcript.setObjectName("DiscussionHistory")
        self.messages = QVBoxLayout(transcript)
        self.messages.setContentsMargins(0, 4, 5, 4)
        self.messages.setAlignment(Qt.AlignTop)
        self.messages.setSpacing(8)
        self.scroll.setWidget(transcript)
        layout.addWidget(self.scroll, 1)
        self.progress = _label("", "Secondary")
        self.progress.hide()
        layout.addWidget(self.progress)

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
        self.input = QPlainTextEdit()
        self.input.setObjectName("NovelChatInput")
        self.input.setAccessibleName("讨论内容")
        self.input.setPlaceholderText("输入问题，和 AI 讨论…")
        self.input.setFixedHeight(94)
        self.input.setTabChangesFocus(True)
        self.input.textChanged.connect(self._draft_changed)
        layout.addWidget(self.input)
        row = QHBoxLayout()
        self.preview = secondary_button("查看提示词")
        self.preview.clicked.connect(self.preview_requested)
        row.addWidget(self.preview)
        self.trace_button = secondary_button("请求记录")
        self.trace_button.clicked.connect(self.trace_requested)
        self.trace_button.hide()
        row.addWidget(self.trace_button)
        row.addStretch()
        self.send = primary_button("发送")
        self.send.clicked.connect(self.send_requested)
        row.addWidget(self.send)
        layout.addLayout(row)
        self.set_sessions(self.sessions)

    def set_sessions(self, sessions: list[Conversation]) -> None:
        self.sessions = sessions
        self.session = sessions[0]
        self._render()

    def set_target(self, target: str) -> None:
        self.target.setText(f"当前讨论 · {target}")

    def set_progress(self, text: str) -> None:
        self.progress.setText(text)
        self.progress.setVisible(bool(text))

    def _new(self) -> None:
        if self.session.messages or self.session.draft or self.session.quote:
            self.sessions.insert(0, Conversation())
            self.set_sessions(self.sessions)
            self.changed.emit()
        self.input.setFocus()

    def _select(self, index: int) -> None:
        if 0 <= index < len(self.sessions):
            self.session = self.sessions[index]
            self._render()

    def _draft_changed(self) -> None:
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
        quote = self.session.quote
        excerpt = " ".join(quote.split())
        self.scope.setText(excerpt[:54] + ("…" if len(excerpt) > 54 else ""))
        self.scope.setVisible(bool(quote))
        self.remove.setVisible(bool(quote))

    def accept_reply(self, question: str, answer: str, turn: DiscussionTurn) -> None:
        if not self.session.messages:
            self.session.title = question.strip().splitlines()[0][:24]
        self.session.turns.append(turn)
        self.session.messages.extend([Message("user", question), Message("assistant", answer)])
        self.session.draft = self.session.quote = ""
        self.session.quote_source = None
        self._render()
        self.changed.emit()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.input.setReadOnly(busy)
        for button in (self.new_button, self.history, self.quote_button, self.remove, self.allow_tools):
            button.setEnabled(not busy)
        self._buttons()

    def _buttons(self) -> None:
        has_question = bool(self.session.draft.strip())
        self.send.setEnabled(has_question and not self._busy)

    def _render(self) -> None:
        with QSignalBlocker(self.input):
            self.input.setPlainText(self.session.draft)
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
            old.deleteLater()
        if not self.session.messages:
            self.messages.addWidget(_label("直接提问，或在中间选中文字后引用。", "Secondary"))
        by_index = {turn.message_index: turn for turn in self.session.turns}
        for index, msg in enumerate(self.session.messages):
            user = msg.role == "user"
            turn = by_index.get(index)
            name = "你" if user else "AI"
            if turn:
                name += " · " + DiscussionSource(turn.stage, turn.chapter).label
            author = _label(name, "Secondary")
            if user:
                author.setAlignment(Qt.AlignRight)
            self.messages.addWidget(author)
            if turn and turn.quote:
                self.messages.addWidget(_label(turn.quote, "NovelQuote"))
            self.messages.addWidget(_label(msg.content, "NovelUserMessage" if user else ""))
            previous = by_index.get(index - 1)
            if not user and previous and previous.sources:
                sources = secondary_button(f"来源 · {len(previous.sources)}")
                sources.clicked.connect(lambda checked=False, turn=previous: self._show_sources(turn))
                self.messages.addWidget(sources, alignment=Qt.AlignLeft)
        self.scroll.sync_content_height()
        bar = self.scroll.verticalScrollBar()
        QTimer.singleShot(0, self, lambda: bar.setValue(bar.maximum()))
        self._buttons()

    def _show_sources(self, turn: DiscussionTurn) -> None:
        text = "\n".join(source.label for source in turn.sources)
        dialog = PromptDialog("讨论来源", "本轮提供给模型的原文位置", (), self, text=text)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
