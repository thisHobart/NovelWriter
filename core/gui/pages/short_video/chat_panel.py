"""Project discussions; the page on screen can be attached, read-only and with unsaved edits."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QBuffer, QEvent, QIODevice, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QImage, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core.gui import icons, theme
from core.short_video.v2.chat_images import MAX_CHAT_IMAGES, ChatImages
from core.short_video.v2.contracts import JsonObject
from core.short_video.v2.conversation import ChatWork, ConversationService
from core.short_video.v2.conversation_context import ConversationContext
from core.short_video.v2.models import WorkspaceError, fingerprint, require
from core.short_video.v2.storyboard_chat import read_storyboard_material
from core.short_video.v2.storyboard_edits import display_text

from .chat_attachments import ChatOffer, chat_attachment, chat_offer
from .chat_image_draft import IMAGE_FILES, UPLOAD_GROUP, ChatImageDraft, ChatInput
from .chat_stream import AiMessage, MessageStream, TypingLine, UserMessage
from .frame_search_card import FrameSearchCard
from .request_preview import RequestPreviewDialog, context_hint
from .shot_edit_panel import ShotEditPanel, earlier_card
from .ui_helpers import create_action_button

if TYPE_CHECKING:
    from .workbench import Workbench

MENU_CONVERSATIONS = 12
# The chip's padding and × beside its text.
CHIP_FRAME = 40
INPUT_HEIGHT = (52, 120)
# The hint under the input is worked out once typing or editing pauses this long.
HINT_DELAY_MS = 400

PANEL_STYLE = f"""
#chatPanel {{ background:{theme.CANVAS}; }}
#chatHead {{ border-bottom:1px solid {theme.LINE}; }}
#chatComposer {{ border-top:1px solid {theme.LINE}; }}
#chatBox {{ border:1px solid {theme.LINE_STRONG}; border-radius:8px; background:{theme.CANVAS}; }}
#chatBox[focused="true"] {{ border-color:{theme.ACCENT}; }}
QPlainTextEdit#chatInput {{ border:0; background:transparent; padding:0; }}
#attachChip {{ background:{theme.ACCENT_TINT}; border-radius:11px; }}
#attachChip QLabel {{ color:{theme.ACCENT}; font-size:{theme.FS_SM}px; }}
QToolButton#detachButton {{ border:0; border-radius:9px; background:transparent; }}
QToolButton#detachButton:hover {{ background:{theme.tint(theme.ACCENT, 40)}; }}
QPushButton#attachButton {{ height:22px; padding:0 10px; border:1px dashed {theme.LINE_STRONG};
    border-radius:11px; color:{theme.INK_600}; font-size:{theme.FS_SM}px; background:transparent; }}
QPushButton#attachButton:hover {{ color:{theme.ACCENT}; border-color:{theme.ACCENT}; }}
QPushButton#attachButton:disabled {{ color:{theme.INK_400}; border-color:{theme.LINE}; }}
QPushButton#linkButton {{ height:22px; padding:0; border:0; background:transparent;
    color:{theme.ACCENT}; font-size:{theme.FS_SM}px; }}
QPushButton#linkButton:disabled {{ color:{theme.INK_400}; }}
QPushButton#conversationButton {{ height:28px; padding:0 8px; text-align:left; }}
QPushButton#newConversationButton {{ height:28px; padding:0; }}
QLabel#contextHint {{ color:{theme.INK_600}; font-size:{theme.FS_SM}px; }}
QLabel#contextHint[warning="true"] {{ color:{theme.WARN}; }}
"""


class AttachChip(QWidget):
    """「附带分镜 · 第 N 镜」 inside the input box: × detaches, the dashed button re-attaches.

    The page on screen says what it offers (see chat_offer); a long label is shortened with
    「…」 to the box's width.
    """

    toggled = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self._checked = True
        self.text, self.parts, self.empty = "", "", ""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SP[1])
        self.chip = QFrame()
        self.chip.setObjectName("attachChip")
        chip_layout = QHBoxLayout(self.chip)
        chip_layout.setContentsMargins(10, 1, 3, 1)
        chip_layout.setSpacing(theme.SP[1])
        self.label = QLabel()
        # Shortened to fit rather than widening the chat.
        self.label.setMinimumWidth(1)
        chip_layout.addWidget(self.label)
        self.detach_button = QToolButton()
        self.detach_button.setObjectName("detachButton")
        self.detach_button.setIcon(icons.icon("close", theme.ACCENT, 12))
        self.detach_button.setFixedSize(18, 18)
        self.detach_button.setCursor(Qt.PointingHandCursor)
        self.detach_button.clicked.connect(lambda: self.setChecked(False))
        chip_layout.addWidget(self.detach_button)
        layout.addWidget(self.chip)
        self.attach_button = QPushButton()
        self.attach_button.setObjectName("attachButton")
        self.attach_button.setCursor(Qt.PointingHandCursor)
        self.attach_button.clicked.connect(lambda: self.setChecked(True))
        layout.addWidget(self.attach_button)
        layout.addStretch()
        self.sync()

    def show_offer(self, offer: ChatOffer) -> None:
        """Name the page on screen; disabled while it has nothing to attach."""
        self.text = "附带" + offer.label if offer.label else ""
        self.parts, self.empty = offer.parts, offer.empty
        self.detach_button.setToolTip(f"不附带{offer.subject}，按普通聊天发送")
        self.attach_button.setText("+ 附带" + offer.subject)
        self.setEnabled(bool(offer.label))
        self.sync()
        self.fit_text()

    def fit_text(self) -> None:
        shown = self.text
        if self.isVisible():
            room = max(40, self.width() - CHIP_FRAME)
            shown = self.label.fontMetrics().elidedText(self.text, Qt.ElideRight, room)
        self.label.setText(shown)
        # A shortened label is spelled out above what the attachment holds.
        self.chip.setToolTip(self.parts if shown == self.text else f"{self.text}\n{self.parts}")

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self.fit_text()

    def isChecked(self) -> bool:  # noqa: N802 - mirrors QCheckBox
        return self._checked

    def setChecked(self, checked: bool) -> None:  # noqa: N802 - mirrors QCheckBox
        if checked == self._checked:
            return
        self._checked = checked
        self.sync()
        self.toggled.emit(checked)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt 命名
        super().changeEvent(event)
        if event.type() == QEvent.EnabledChange:
            self.sync()

    def sync(self) -> None:
        attached = self._checked and self.isEnabled()
        self.chip.setVisible(attached)
        self.attach_button.setVisible(not attached)
        self.attach_button.setToolTip(self.parts if self.isEnabled() else self.empty)


class FocusFrame(QObject):
    """Outline the input box in the accent colour while you type."""

    def __init__(self, box: QFrame) -> None:
        super().__init__(box)
        self.box = box

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt 命名
        if event.type() in (QEvent.FocusIn, QEvent.FocusOut):
            self.box.setProperty("focused", event.type() == QEvent.FocusIn)
            self.box.style().unpolish(self.box)
            self.box.style().polish(self.box)
        return False


class ChatPanel(QWidget):
    tool_event = Signal(object)

    def __init__(self, workbench: Workbench) -> None:
        super().__init__()
        self.workbench, self.conversation_id = workbench, None
        self.live_frame_card: JsonObject | None = None
        self.frame_cards: dict[str, FrameSearchCard] = {}
        self.tool_event.connect(self.show_tool_event, Qt.QueuedConnection)
        self.setObjectName("chatPanel")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(PANEL_STYLE)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        head = QWidget()
        head.setObjectName("chatHead")
        head.setAttribute(Qt.WA_StyledBackground, True)
        head.setFixedHeight(48)
        title_bar = QHBoxLayout(head)
        title_bar.setContentsMargins(theme.SP[4], 0, theme.SP[3], 0)
        title_bar.setSpacing(theme.SP[2])
        heading = QLabel("与 AI 讨论")
        heading.setStyleSheet(f"font-size:{theme.FS_LG}px; font-weight:600")
        title_bar.addWidget(heading, 1)
        self.conversation_button = QPushButton("对话")
        self.conversation_button.setObjectName("conversationButton")
        self.conversation_button.setToolTip("切换对话")
        self.conversation_button.setMaximumWidth(170)
        self.history_menu = QMenu(self.conversation_button)
        self.history_menu.aboutToShow.connect(self.fill_history_menu)
        self.conversation_button.setMenu(self.history_menu)
        title_bar.addWidget(self.conversation_button)
        self.new_button = QPushButton()
        self.new_button.setObjectName("newConversationButton")
        self.new_button.setIcon(icons.icon("plus", theme.INK_600, 14))
        self.new_button.setFixedSize(28, 28)
        self.new_button.setToolTip("新对话")
        self.new_button.clicked.connect(lambda: workbench.perform(self.create))
        title_bar.addWidget(self.new_button)
        layout.addWidget(head)
        self.conversations = QComboBox(self)
        self.conversations.hide()

        self.messages = MessageStream()
        layout.addWidget(self.messages, 1)
        self.current_messages: list[JsonObject] = []
        self.rendered_with_page = False
        # What the message stream was last drawn from; the same input is not drawn again.
        self.drawn_from: str | None = None
        self.edit_panel = ShotEditPanel(self, workbench)

        composer = QWidget()
        composer.setObjectName("chatComposer")
        composer.setAttribute(Qt.WA_StyledBackground, True)
        composer_layout = QVBoxLayout(composer)
        composer_layout.setContentsMargins(theme.SP[3], theme.SP[2], theme.SP[3], theme.SP[3])
        self.box = QFrame()
        self.box.setObjectName("chatBox")
        box_layout = QVBoxLayout(self.box)
        box_layout.setContentsMargins(10, theme.SP[2], 10, theme.SP[2])
        box_layout.setSpacing(6)
        self.context_panel = QWidget()
        context_layout = QHBoxLayout(self.context_panel)
        context_layout.setContentsMargins(0, 0, 0, 0)
        self.attach_shot = AttachChip()
        self.context_label = self.attach_shot.label
        context_layout.addWidget(self.attach_shot)
        box_layout.addWidget(self.context_panel)
        self.context_panel.hide()
        self.attach_shot_images = QCheckBox("附带本镜图片")
        self.attach_shot_images.setObjectName("attachShotImages")
        self.attach_shot_images.setChecked(True)
        self.attach_shot_images.setToolTip("随本轮发送右侧已选参考图和首尾帧的画面")
        self.attach_shot_images.hide()
        box_layout.addWidget(self.attach_shot_images)
        # Pages you chose not to attach; the others stay attached.
        self.detached: set[str] = set()
        self.attach_shot.toggled.connect(self.attach_toggled)
        self.image_draft = ChatImageDraft(self.chat_image_path)
        box_layout.addWidget(self.image_draft)
        self.input = ChatInput()
        self.input.setObjectName("chatInput")
        self.input.setFrameShape(QFrame.NoFrame)
        self.input.setPlaceholderText("输入消息，与 AI 对话")
        self.input.document().setDocumentMargin(0)
        self.input.textChanged.connect(self.fit_input)
        self.input.installEventFilter(FocusFrame(self.box))
        box_layout.addWidget(self.input)
        box_foot = QHBoxLayout()
        box_foot.setSpacing(theme.SP[2])
        self.add_image_button = QToolButton()
        self.add_image_button.setText("添加图片")
        self.add_image_button.setToolTip("选择文件，也可以在输入框粘贴或拖入图片")
        self.add_image_button.setPopupMode(QToolButton.MenuButtonPopup)
        image_menu = QMenu(self.add_image_button)
        image_menu.addAction("添加对照组…", lambda: workbench.perform(self.choose_image_group))
        self.add_image_button.setMenu(image_menu)
        self.add_image_button.clicked.connect(lambda: workbench.perform(self.choose_image_files))
        box_foot.addWidget(self.add_image_button)
        self.preview_context_button = create_action_button(
            "查看附带内容", self.preview_context, box_foot, workbench
        )
        self.preview_context_button.setObjectName("linkButton")
        self.preview_context_button.setCursor(Qt.PointingHandCursor)
        box_foot.addStretch()
        self.send_button = create_action_button(
            "发送", self.send_or_stop, box_foot, workbench, primary=True
        )
        self.send_button.setFixedHeight(28)
        box_layout.addLayout(box_foot)
        composer_layout.addWidget(self.box)
        self.context_hint = QLabel()
        self.context_hint.setObjectName("contextHint")
        self.context_hint.setWordWrap(True)
        self.context_hint.hide()
        composer_layout.addWidget(self.context_hint)
        layout.addWidget(composer)
        self.hint_timer = QTimer(self)
        self.hint_timer.setSingleShot(True)
        self.hint_timer.setInterval(HINT_DELAY_MS)
        # Only a panel on screen works the hint out; showEvent catches up.
        self.hint_timer.timeout.connect(lambda: self.isVisible() and self.update_context_hint())
        self.input.textChanged.connect(self.hint_timer.start)
        self.attach_shot_images.toggled.connect(lambda _: self.hint_timer.start())
        self.image_draft.changed.connect(self.refresh_attachment_controls)
        self.input.image_files_added.connect(lambda paths: workbench.perform(lambda: self.add_image_files(paths)))
        self.input.image_pasted.connect(lambda image: workbench.perform(lambda: self.add_pasted_image(image)))
        self.fit_input()
        self.conversations.currentIndexChanged.connect(lambda: workbench.perform(self.select))
        self.setMinimumWidth(280)

    # -- input -----------------------------------------------------------------------------

    def chat_image_path(self, image: JsonObject) -> Path | None:
        try:
            path = ChatImages(self.workbench.output_dir).path(image)
            return path if path.is_file() else None
        except (OSError, ValueError, KeyError, WorkspaceError):
            return None

    def choose_image_files(self, group_label: str = UPLOAD_GROUP) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "添加聊天图片", "", IMAGE_FILES)
        if paths:
            self.add_image_files(paths, group_label)

    def choose_image_group(self) -> None:
        label, accepted = QInputDialog.getText(self, "添加对照组", "分组名称", text="方案 A")
        if accepted:
            label = label.strip()
            require(bool(label), "INVALID_INPUT", "请输入分组名称")
            self.choose_image_files(label)

    def check_image_draft_limit(self, count: int) -> None:
        pending_count = sum(len(group["images"]) for group in self.image_draft.groups)
        require(pending_count + count <= MAX_CHAT_IMAGES, "INVALID_INPUT", f"每轮最多附带 {MAX_CHAT_IMAGES} 张图片")

    def add_image_files(self, paths: Sequence[str], group_label: str = UPLOAD_GROUP) -> None:
        if not paths:
            return
        self.check_image_draft_limit(len(paths))
        store = ChatImages(self.workbench.output_dir)
        self.image_draft.add_uploads([store.import_file(path) for path in paths], group_label)
        self.input.setFocus()

    def add_pasted_image(self, image: QImage) -> None:
        self.check_image_draft_limit(1)
        buffer = QBuffer()
        require(
            buffer.open(QIODevice.WriteOnly) and image.save(buffer, "PNG"),
            "INVALID_INPUT", "剪贴板图片无法读取",
        )
        saved = ChatImages(self.workbench.output_dir).import_bytes(bytes(buffer.data()), name="粘贴图片.png")
        self.image_draft.add_uploads([saved], UPLOAD_GROUP)

    def reuse_image_group(self, group: JsonObject) -> None:
        self.check_image_draft_limit(len(group["images"]))
        self.image_draft.reuse(group)
        self.input.setFocus()

    def clear_image_draft(self) -> None:
        self.image_draft.clear()

    def fit_input(self) -> None:
        """Grow with the text from two lines up to about five, then scroll."""
        lines = max(2, int(self.input.document().documentLayout().documentSize().height()))
        height = lines * self.input.fontMetrics().lineSpacing() + 2 * self.input.frameWidth() + 6
        self.input.setFixedHeight(min(INPUT_HEIGHT[1], max(INPUT_HEIGHT[0], height)))

    def chatting(self) -> bool:
        active = self.workbench.tasks.works.get("text")
        return (
            isinstance(active, ChatWork)
            and self.workbench.tasks.busy("text")
            and active.command["conversation_id"] == self.conversation_id
        )

    def refresh_send_button(self) -> None:
        """While this conversation waits for a reply, 「发送」 turns into 「停止」."""
        chatting = self.chatting()
        self.send_button.setText("停止" if chatting else "发送")
        self.send_button.setIcon(icons.icon("stop", theme.INK_600, 12) if chatting else QIcon())
        self.send_button.setProperty("variant", "secondary" if chatting else "primary")
        self.send_button.style().unpolish(self.send_button)
        self.send_button.style().polish(self.send_button)
        self.send_button.setEnabled(chatting or not self.workbench.tasks.busy("text"))

    def send_or_stop(self) -> None:
        if self.chatting():
            self.stop()
        else:
            self.send()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        self.hint_timer.start()

    def request_preview(self) -> tuple[ConversationContext, bool]:
        """The request a send would make now with what is typed so far, and if it attaches."""
        question = self.input.toPlainText()
        options = self.request_options(question)
        context = self.service().preview(self.conversation_id, question, **options)
        return context, options["attachment"] is not None

    def request_options(self, question: str) -> JsonObject:
        attachment = self.selected_attachment(question)
        return {
            "attachment": attachment,
            "frame_target": self.frame_target(attachment),
            "video_inspection": self.video_inspection(attachment),
            "image_tools": attachment is not None,
            "asset_prompt_without_attachment": self.asset_prompt_without_attachment(attachment),
            "image_groups": self.image_draft.groups,
            "attach_shot_images": self.attach_shot_images.isChecked(),
        }

    def update_context_hint(self) -> None:
        """「较早 3 轮的 AI 回复没有带上…」 under the input; a warning when nothing fits."""
        warning = False
        try:
            hint = context_hint(self.request_preview()[0])
        except WorkspaceError as exc:
            hint, warning = str(exc), True
        self.context_hint.setText(hint)
        self.context_hint.setProperty("warning", warning)
        self.context_hint.style().unpolish(self.context_hint)
        self.context_hint.style().polish(self.context_hint)
        self.context_hint.setVisible(bool(hint))

    # -- attached page ---------------------------------------------------------------------

    def shown_page(self) -> object | None:
        pages = self.workbench.shown_pages()
        return pages[0] if pages else None

    def refresh_reference(self) -> None:
        """The chip follows the page on screen: what it offers, and whether you detached it."""
        if self.frame_cards or (self.edit_panel.page() is not None) != self.rendered_with_page:
            self.render_messages(self.current_messages)
        self.edit_panel.update_from(self.current_messages)
        offer = chat_offer(self.shown_page())
        self.context_panel.setVisible(offer is not None)
        self.refresh_attachment_controls()
        if offer is None:
            return
        self.attach_shot.blockSignals(True)
        self.attach_shot.setChecked(offer.key not in self.detached)
        self.attach_shot.blockSignals(False)
        self.attach_shot.show_offer(offer)

    def refresh_attachment_controls(self) -> None:
        self.hint_timer.start()
        offer = chat_offer(self.shown_page())
        attached = bool(offer and offer.label and offer.key not in self.detached)
        has_shot_images = (
            attached and offer is not None and offer.key == "shot_video"
            and any(self.workbench.specs.media.image_selection().values())
        )
        self.attach_shot_images.setVisible(has_shot_images)
        self.preview_context_button.setVisible(attached or bool(self.image_draft.groups))

    def attach_toggled(self, checked: bool) -> None:
        offer = chat_offer(self.shown_page())
        if offer is not None:
            if checked:
                self.detached.discard(offer.key)
            else:
                self.detached.add(offer.key)
        self.refresh_reference()

    def selected_attachment(self, question: str = "") -> JsonObject | None:
        """What the page on screen attaches to a message; shots the question names come in full."""
        page = self.shown_page()
        offer = chat_offer(page)
        if offer is None or offer.key in self.detached:
            return None
        return chat_attachment(self.workbench, page, question)

    def frame_target(self, attachment: JsonObject | None) -> JsonObject | None:
        if attachment and attachment["page"] == "shot_video" and self.workbench.showing_shot_tab():
            return self.workbench.specs.media.frame_target()
        return None

    def asset_prompt_without_attachment(self, attachment: JsonObject | None) -> bool:
        if attachment is not None:
            return False
        offer = chat_offer(self.shown_page())
        return offer is not None and offer.key == "asset_prompts"

    def video_inspection(self, attachment: JsonObject | None) -> JsonObject | None:
        if attachment and attachment["page"] == "shot_video" and self.workbench.showing_shot_tab():
            return self.workbench.specs.media.video_inspection()
        return None

    def preview_context(self) -> None:
        """Everything the next send gives the AI: rules (folded), past turns, this message."""
        context, attached = self.request_preview()
        RequestPreviewDialog(
            self, context, self.service().max_context_chars, attached=attached, image_path=self.chat_image_path
        ).exec()

    # -- conversations ---------------------------------------------------------------------

    def fill_history_menu(self) -> None:
        self.history_menu.clear()
        count = self.conversations.count()
        for index in range(min(count, MENU_CONVERSATIONS)):
            action = self.history_menu.addAction(
                self.conversations.itemText(index),
                lambda index=index: self.conversations.setCurrentIndex(index),
            )
            action.setCheckable(True)
            action.setChecked(index == self.conversations.currentIndex())
        if count > MENU_CONVERSATIONS:
            self.history_menu.addAction(
                "更多对话…", lambda: self.workbench.perform(self.choose_conversation)
            )

    def choose_conversation(self) -> None:
        labels = [self.conversations.itemText(i) for i in range(self.conversations.count())]
        if not labels:
            return
        label, ok = QInputDialog.getItem(
            self, "已有对话", "选择对话", labels, max(0, self.conversations.currentIndex()), False
        )
        if ok:
            self.conversations.setCurrentIndex(labels.index(label))

    def service(self) -> ConversationService:
        return ConversationService(
            self.workbench.repository, self.workbench.model(), transport=self.workbench.transport
        )

    def create(self) -> None:
        conversation = self.service().store.create()
        self.conversation_id = conversation["id"]
        self.workbench.settings.setValue(
            self.workbench.setting_key("conversation"), self.conversation_id
        )
        self.refresh()

    def select(self) -> None:
        if self.conversations.currentData():
            self.conversation_id = self.conversations.currentData()
            self.workbench.settings.setValue(
                self.workbench.setting_key("conversation"), self.conversation_id
            )
            self.refresh()

    def refresh(self) -> None:
        conversations = self.service().store.list()
        self.conversation_id = self.conversation_id or self.workbench.settings.value(
            self.workbench.setting_key("conversation"), ""
        )
        self.conversations.blockSignals(True)
        self.conversations.clear()
        for conversation in conversations:
            self.conversations.addItem(
                conversation["title"] + " · " + conversation["updated_at"][:16], conversation["id"]
            )
        index = self.conversations.findData(self.conversation_id)
        self.conversations.setCurrentIndex(index if index >= 0 else 0)
        self.conversation_id = self.conversations.currentData()
        self.conversations.blockSignals(False)
        current = next((c for c in conversations if c["id"] == self.conversation_id), None)
        title = current["title"] if current else "对话"
        self.conversation_button.setText(
            self.conversation_button.fontMetrics().elidedText(title, Qt.ElideRight, 120)
        )
        self.conversation_button.setToolTip(
            "切换对话 · " + self.conversations.currentText() if current else "切换对话"
        )
        messages = list(
            self.service().store.get(self.conversation_id)["messages"]
            if self.conversation_id
            else []
        )
        pending = self.pending_message(messages)
        if pending is not None:
            messages.append(pending)
        self.current_messages = messages
        self.render_messages(messages)
        self.refresh_send_button()
        self.refresh_reference()

    # -- messages --------------------------------------------------------------------------

    def pending_message(self, messages: list[JsonObject]) -> JsonObject | None:
        """Your request while the reply is on its way, before the task has saved it."""
        if not self.chatting() or (
            messages and messages[-1]["role"] == "user" and messages[-1]["status"] == "pending"
        ):
            return None
        command = self.workbench.tasks.works["text"].command
        snapshot = command["context_snapshot"]
        return {
            "id": "pending",
            "role": "user",
            "content": command["user_text"],
            "status": "pending",
            **({"image_groups": command["image_groups"]} if command.get("image_groups") else {}),
            **{
                k: snapshot[k]
                for k in ("storyboard_reference", "storyboard_edit", "attached")
                if k in snapshot
            },
        }

    def show_tool_event(self, event: JsonObject) -> None:
        work = self.workbench.tasks.works.get("text")
        if (
            isinstance(work, ChatWork)
            and not work.token.cancelled
            and work.command["request_id"] == event["request_id"]
            and self.workbench.output_dir == event["project"]
        ):
            self.live_frame_card = event
            if self.conversation_id == event["conversation_id"]:
                self.render_messages(self.current_messages)

    def visible_frame_target(self) -> tuple | None:
        if not self.workbench.showing_shot_tab():
            return None
        media = self.workbench.specs.media
        return (
            media.target.get("shot_id"),
            media.target.get("storyboard_version_id"),
            media.loaded_workflow_id,
        )

    def apply_frame_card(self, conversation_id: str, message_id: str, bindings: JsonObject) -> None:
        require(
            self.conversation_id == conversation_id and self.workbench.showing_shot_tab(),
            "STALE_INPUT",
            "请回到原会话和镜头后应用",
        )
        store = self.service().store
        messages = store.get(conversation_id)["messages"]
        message = next((row for row in messages if row["id"] == message_id), {})
        card = message.get("frame_card", {})
        if card.get("state") == "applied":
            self.refresh()
            return
        require(
            card.get("state") == "ready"
            and bindings.keys() == card["bindings"].keys()
            and all(
                any(image["image_id"] == image_id for image in card["candidates"][role])
                for role, image_id in bindings.items()
            ),
            "STALE_INPUT",
            "请选择有效的首尾帧候选",
        )
        self.workbench.specs.media.set_shot_frames(card["target"], bindings)
        try:
            store.frame_card_applied(conversation_id, message_id, bindings)
        except (OSError, WorkspaceError) as exc:
            raise WorkspaceError(
                "SAVE_FAILED", "首尾帧已保存，聊天卡片状态未保存，可再次点击应用"
            ) from exc
        self.refresh()

    def render_messages(self, messages: Sequence[JsonObject]) -> None:
        bar = self.messages.verticalScrollBar()
        follow = self.messages.at_end() or not self.messages.items
        position = bar.value()
        page = self.edit_panel.page()
        self.rendered_with_page = page is not None
        shots = page.editor.draft_snapshot()["shots"] if page else None
        typing = self.chatting() and (not messages or messages[-1]["role"] == "user")
        live = self.live_frame_card if typing else None
        if live:
            work = self.workbench.tasks.works.get("text")
            if (
                not isinstance(work, ChatWork)
                or live["conversation_id"] != self.conversation_id
                or live["request_id"] != work.command["request_id"]
                or work.token.cancelled
            ):
                live = None
        visible_target = (
            self.visible_frame_target() if any(m.get("frame_card") for m in messages) else None
        )
        # Bubbles, cards under replies and 「正在回复…」 depend only on these; when none
        # changed, the stream already shows them and keeps its scroll position.
        drawn_from = fingerprint(
            [self.conversation_id, list(messages), shots, typing, live, visible_target]
        )
        if drawn_from == self.drawn_from:
            return
        self.drawn_from = drawn_from
        previous_cards, self.frame_cards = self.frame_cards, {}
        self.messages.clear(keep=self.edit_panel)
        for index, message in enumerate(messages):
            if message["role"] == "user":
                reference = message.get("storyboard_reference")
                tag = message.get("attached", {}).get("label", "")
                if reference:
                    tag = f"第 {reference['order']} 镜"
                    if reference["unsaved"]:
                        tag += " · 含未保存修改"
                self.messages.add(UserMessage(
                    message["content"], tag,
                    image_groups=message.get("image_groups", ()),
                    image_path=self.chat_image_path,
                    reuse_image_group=self.reuse_message_image_group if message["status"] != "pending" else None,
                ))
                continue
            reply = AiMessage(display_text(message["content"]))
            if card := message.get("frame_card"):
                target = card["target"]
                location = (
                    (target["shot_id"], target["storyboard_version_id"], target["workflow_id"])
                    if target else None
                )
                previous = previous_cards.get(message["id"])
                frame_card = FrameSearchCard(
                    self.workbench.output_dir,
                    card,
                    enabled=location is not None and visible_target == location,
                    apply=lambda bindings, cid=self.conversation_id, mid=message["id"]: (
                        self.apply_frame_card(cid, mid, bindings)
                    ),
                    choices=previous.selections if previous and card["state"] == "ready" else None,
                )
                self.frame_cards[message["id"]] = frame_card
                reply.add_card(frame_card)
            if shots is not None and message["status"] == "complete":
                if index == len(messages) - 1:
                    reply.add_card(self.edit_panel)
                else:
                    card = earlier_card(list(messages), index, shots)
                    if card is not None:
                        reply.add_card(card)
            self.messages.add(reply)
        if typing:
            self.messages.add(
                FrameSearchCard(self.workbench.output_dir, live) if live else TypingLine()
            )
        self.messages.sync_content_height()
        self.messages.scroll_to(None if follow else position)

    def relayout_stream(self, *, follow: bool | None = None) -> None:
        """Cards changed height: re-measure the stream, staying at the latest message if there."""
        at_end = self.messages.at_end() if follow is None else follow
        position = self.messages.verticalScrollBar().value()
        self.edit_panel.updateGeometry()
        host = self.edit_panel.parentWidget()
        if host is not None:
            host.updateGeometry()
        self.messages.sync_content_height()
        self.messages.scroll_to(None if at_end else position)

    def reuse_message_image_group(self, group: JsonObject) -> None:
        self.workbench.perform(lambda: self.reuse_image_group(group))

    # -- sending ---------------------------------------------------------------------------

    def stop(self) -> None:
        active = self.workbench.tasks.works.get("text")
        if (
            isinstance(active, ChatWork)
            and active.command["conversation_id"] == self.conversation_id
        ):
            self.workbench.tasks.runners["text"].cancel_current()

    def send(self) -> None:
        require(not self.workbench.tasks.busy("text"), "PROJECT_BUSY", "已有任务运行，请等待或停止")
        question = self.input.toPlainText()
        if not self.conversation_id:
            self.create()
        self.live_frame_card = None
        command = self.service().prepare(self.conversation_id, question, **self.request_options(question))
        self.workbench.submit(
            ChatWork(
                self.workbench.repository,
                command,
                transport=self.workbench.transport,
                on_tool_event=self.tool_event.emit,
            ),
            self.send_button,
        )
        self.input.clear()
        self.clear_image_draft()

    def send_edit(self, items: list[JsonObject]) -> None:
        """Ask for revised shots; the selected shot stays the discussion's current shot."""
        require(not self.workbench.tasks.busy("text"), "PROJECT_BUSY", "已有任务运行，请等待或停止")
        page = self.workbench.storyboard
        require(page.record is not None, "INVALID_INPUT", "请先生成分镜")
        draft = page.editor.draft_snapshot()
        selected = page.editor.selected_shots()
        wanted = {item["shot_id"] for item in items}
        text = "按清单修改第 " + "、".join(str(item["order"]) for item in items) + " 镜"
        attachment = read_storyboard_material(
            self.workbench.repository,
            draft,
            selected[0] if selected else items[0]["shot_id"],
            page.record,
            unsaved=page.dirty,
            edit_items=items,
        )
        if not self.conversation_id:
            self.create()
        try:
            command = self.service().prepare(
                self.conversation_id,
                text,
                attachment=attachment,
                storyboard_edit={
                    "shots": [s for s in draft["shots"] if s["shot_id"] in wanted],
                    "entities": page.editor.catalog,
                },
            )
        except WorkspaceError as exc:
            if exc.code == "CONTEXT_TOO_LARGE":
                raise WorkspaceError(
                    "CONTEXT_TOO_LARGE", "所选镜头的内容超过对话容量，请少勾选几个镜头"
                ) from exc
            raise
        self.workbench.submit(
            ChatWork(self.workbench.repository, command, transport=self.workbench.transport),
            self.send_button,
        )
