"""Chat messages as widgets: your messages on the right, AI replies on the left, cards inline."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TypeAlias

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import (
    QFont,
    QImageReader,
    QPixmap,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
)
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core.gui import theme
from core.gui.widgets.controls import VScrollArea
from core.short_video.v2.contracts import JsonObject
from core.short_video.v2.models import WorkspaceError

BUBBLE_PAD = (12, 8)
# What a message carried, such as 「人物提示词 · 阿澈（常态）」, shortened beyond this width.
TAG_WIDTH = 220
THUMBNAIL_SIZE = QSize(96, 64)
IMAGE_SOURCES = {"shot": "镜头用图", "upload": "手动上传", "history": "历史附件"}
ImagePathResolver: TypeAlias = Callable[[JsonObject], str | Path | None]


def wrap_height(widget: QWidget) -> QWidget:
    """Height follows width, so the stream can lay out wrapped text before it is shown."""
    policy = widget.sizePolicy()
    policy.setHeightForWidth(True)
    widget.setSizePolicy(policy)
    return widget


def reveal(widget: QWidget) -> None:
    """Show now the children Qt would show on its next pass, so they count in heights measured
    right away: a child added to a visible widget stays hidden until that queued show runs."""
    for child in widget.findChildren(QWidget):
        if (
            child.isHidden()
            and not child.isWindow()
            and not child.testAttribute(Qt.WA_WState_ExplicitShowHide)
        ):
            child.show()


def markdown_html(text: str, font: QFont) -> str:
    document = QTextDocument()
    document.setDefaultFont(font)
    document.setMarkdown(
        text, QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML
    )
    block = document.begin()
    while block.isValid():
        block_format = block.blockFormat()
        block_format.setLineHeight(150, QTextBlockFormat.ProportionalHeight.value)
        if block_format.bottomMargin() > theme.SP[2]:
            block_format.setBottomMargin(theme.SP[2])
        cursor = QTextCursor(block)
        cursor.setBlockFormat(block_format)
        if block_format.headingLevel():
            # Headings read as bold body text instead of the document's oversized headings.
            heading = QTextCharFormat()
            heading.setProperty(QTextFormat.FontSizeAdjustment, 0)
            heading.setProperty(QTextFormat.FontPixelSize, theme.FS_MD)
            heading.setFontWeight(QFont.Weight.DemiBold)
            cursor.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
            cursor.mergeCharFormat(heading)
        block = block.next()
    return document.toHtml()


def meta_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setStyleSheet(f"font-size:{theme.FS_XS}px; color:{theme.INK_400}")
    return label


def chat_thumbnail(image: JsonObject, image_path: ImagePathResolver | None, size: QSize) -> QPixmap:
    try:
        path = image_path(image) if image_path is not None else None
    except (OSError, ValueError, WorkspaceError):
        return QPixmap()
    if path is None:
        return QPixmap()
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    original_size = reader.size()
    if original_size.isValid():
        reader.setScaledSize(original_size.scaled(size, Qt.KeepAspectRatio))
    data = reader.read()
    if data.isNull():
        return QPixmap()
    return QPixmap.fromImage(data).scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)


class Bubble(QLabel):
    """Your message: as wide as its longest line, wrapping at most at 88% of the stream."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setTextFormat(Qt.PlainText)
        self.setWordWrap(True)
        self.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.setContentsMargins(BUBBLE_PAD[0], BUBBLE_PAD[1], BUBBLE_PAD[0], BUBBLE_PAD[1])
        self.setStyleSheet(
            f"background:{theme.ACCENT_TINT}; border-radius:10px;"
            f" border-bottom-right-radius:3px"
        )
        wrap_height(self)
        self.ensurePolished()
        self.setMaximumWidth(self.natural_width())

    def natural_width(self) -> int:
        metrics = self.fontMetrics()
        lines = self.text().splitlines() or [""]
        return max(metrics.horizontalAdvance(line) for line in lines) + 2 * BUBBLE_PAD[0] + 4

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 命名
        width = min(self.natural_width(), 160)
        return QSize(width, self.heightForWidth(width))


class ChatImageGroup(QWidget):
    """A group in the order sent, shared by previews and past messages."""

    def __init__(
        self,
        group: JsonObject,
        *,
        image_path: ImagePathResolver | None = None,
        reuse_image_group: Callable[[JsonObject], None] | None = None,
    ) -> None:
        super().__init__()
        self.setObjectName("chatImageGroup")
        self.setStyleSheet(
            f"QWidget#chatImageGroup {{ border:1px solid {theme.LINE}; border-radius:{theme.RADIUS_CARD}px; }}"
        )
        layout = QVBoxLayout(self)
        margin = theme.SP[2]
        layout.setContentsMargins(margin, margin, margin, margin)
        layout.setSpacing(theme.SP[1])
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        source = IMAGE_SOURCES[group["source"]]
        heading = QLabel(group["label"])
        heading.setTextFormat(Qt.PlainText)
        heading.setWordWrap(True)
        heading.setToolTip(source)
        heading.setAccessibleDescription(source)
        header.addWidget(heading, 1)
        header.addWidget(meta_label(source))
        layout.addLayout(header)

        gallery = QWidget()
        row = QHBoxLayout(gallery)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SP[2])
        available = True
        for image in group["images"]:
            item = QWidget()
            item.setFixedWidth(THUMBNAIL_SIZE.width())
            column = QVBoxLayout(item)
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(theme.SP[1])
            description = f"{image['label']} · {image['name']}"
            thumb = QLabel()
            thumb.setObjectName("chatImageThumbnail")
            thumb.setFixedSize(THUMBNAIL_SIZE)
            thumb.setAlignment(Qt.AlignCenter)
            thumb.setStyleSheet(f"background:{theme.RAIL}; border-radius:{theme.RADIUS}px")
            thumb.setToolTip(description)
            thumb.setAccessibleName(description)
            pixmap = chat_thumbnail(image, image_path, THUMBNAIL_SIZE)
            if pixmap.isNull():
                thumb.setText("图片不可用")
                available = False
            else:
                thumb.setPixmap(pixmap)
            column.addWidget(thumb)
            for value in (image["label"], image["name"]):
                label = meta_label(value)
                label.setTextFormat(Qt.PlainText)
                label.setText(label.fontMetrics().elidedText(value, Qt.ElideRight, THUMBNAIL_SIZE.width()))
                label.setToolTip(description)
                column.addWidget(label)
            row.addWidget(item)
        gallery.adjustSize()
        scroll = QScrollArea()
        scroll.setObjectName("chatImageGallery")
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        scroll.setFixedHeight(gallery.sizeHint().height() + scroll.horizontalScrollBar().sizeHint().height())
        scroll.setWidget(gallery)
        layout.addWidget(scroll)

        if reuse_image_group is not None:
            reuse = QToolButton()
            reuse.setObjectName("reuseChatImageGroup")
            reuse.setText("再次使用")
            reuse.setAutoRaise(True)
            reuse.setEnabled(available)
            reuse.setToolTip("将这组图片添加到当前消息" if available else "这组图片有文件不可用")
            reuse.clicked.connect(lambda: reuse_image_group(group))
            header.addWidget(reuse)

class UserMessage(QWidget):
    def __init__(
        self,
        text: str,
        tag: str = "",
        *,
        image_groups: Sequence[JsonObject] = (),
        image_path: ImagePathResolver | None = None,
        reuse_image_group: Callable[[JsonObject], None] | None = None,
    ) -> None:
        super().__init__()
        self.plain = "你" + (f" · {tag}" if tag else "") + "\n" + text
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SP[1])
        meta = QHBoxLayout()
        meta.setSpacing(6)
        meta.addStretch()
        if tag:
            self.tag = QLabel(self.fontMetrics().elidedText(tag, Qt.ElideRight, TAG_WIDTH))
            self.tag.setToolTip(tag)
            self.tag.setStyleSheet(
                f"font-size:{theme.FS_XS}px; color:{theme.ACCENT}; background:{theme.ACCENT_TINT};"
                f" border-radius:3px; padding:0 5px"
            )
            meta.addWidget(self.tag)
        meta.addWidget(meta_label("你"))
        layout.addLayout(meta)
        row = QHBoxLayout()
        row.setSpacing(0)
        row.addStretch(12)
        if text or not image_groups:
            self.bubble = Bubble(text)
            row.addWidget(self.bubble, 88)
            layout.addLayout(row)
        for group in image_groups:
            image_row = QHBoxLayout()
            image_row.setSpacing(0)
            image_row.addStretch(12)
            image_row.addWidget(
                ChatImageGroup(group, image_path=image_path, reuse_image_group=reuse_image_group), 88
            )
            layout.addLayout(image_row)
        wrap_height(self)


class AiMessage(QWidget):
    """A reply on the left without a background; cards about it sit right under the text."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.plain = "AI\n" + text
        self.cards = QVBoxLayout()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SP[1])
        layout.addWidget(meta_label("AI"))
        self.body = QLabel()
        self.body.setTextFormat(Qt.RichText)
        self.body.setWordWrap(True)
        self.body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.body.ensurePolished()
        self.body.setText(markdown_html(text, self.body.font()))
        wrap_height(self.body)
        layout.addWidget(self.body)
        self.cards.setContentsMargins(0, theme.SP[1], 0, 0)
        self.cards.setSpacing(theme.SP[2])
        layout.addLayout(self.cards)
        wrap_height(self)

    def add_card(self, card: QWidget) -> None:
        self.cards.addWidget(card)


class TypingLine(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.plain = "AI\n正在回复…"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SP[1])
        layout.addWidget(meta_label("AI"))
        text = QLabel("正在回复…")
        text.setStyleSheet(f"font-size:{theme.FS_SM}px; color:{theme.INK_400}")
        layout.addWidget(text)


class MessageStream(VScrollArea):
    """The conversation, filling the panel's height and scrolling as one column."""

    def __init__(self) -> None:
        super().__init__()
        self.inner = QWidget()
        self.inner.setObjectName("chatStream")
        self.inner.setAttribute(Qt.WA_StyledBackground, True)
        self.inner.setStyleSheet(f"#chatStream {{ background:{theme.CANVAS}; }}")
        self.column = QVBoxLayout(self.inner)
        self.column.setContentsMargins(theme.SP[4], theme.SP[4], theme.SP[4], theme.SP[2])
        self.column.setSpacing(theme.SP[4])
        self.column.addStretch(1)
        self.items: list[QWidget] = []
        self.setWidget(self.inner)

    def clear(self, keep: QWidget) -> None:
        """Drop every message; `keep` (the live card) moves back to the stream unshown."""
        if keep.parentWidget() is not self.inner:
            keep.setParent(self.inner)
        for widget in self.items:
            self.column.removeWidget(widget)
            if widget is not keep:
                # Hide, never detach: a message added moment ago still has Qt's queued show
                # pending, and a detached widget would open as its own window until deleted.
                widget.hide()
                widget.deleteLater()
        self.items.clear()

    def add(self, widget: QWidget) -> None:
        self.column.insertWidget(self.column.count() - 1, wrap_height(widget))
        if not widget.testAttribute(Qt.WA_WState_ExplicitShowHide):
            widget.show()
        reveal(widget)
        self.items.append(widget)

    def toPlainText(self) -> str:  # noqa: N802 - mirrors QTextEdit
        return "\n\n".join(getattr(widget, "plain", "") for widget in self.items)

    def at_end(self) -> bool:
        bar = self.verticalScrollBar()
        return bar.value() >= bar.maximum() - theme.SP[1]

    def scroll_to(self, position: int | None) -> None:
        """None follows the latest message once the new layout has settled."""

        def apply() -> None:
            bar = self.verticalScrollBar()
            bar.setValue(bar.maximum() if position is None else position)

        apply()
        QTimer.singleShot(0, apply)
