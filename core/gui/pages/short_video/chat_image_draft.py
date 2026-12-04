"""Local images waiting to be sent with the chat input."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QMimeData, QSize, Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core.gui import icons, theme
from core.short_video.v2.contracts import JsonObject

from .chat_stream import chat_thumbnail

IMAGE_FILES = "图片 (*.png *.jpg *.jpeg *.webp)"
UPLOAD_GROUP = "本轮上传"
PHOTO_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def image_files(source: QMimeData) -> list[str]:
    return [
        url.toLocalFile()
        for url in source.urls()
        if url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in PHOTO_SUFFIXES
    ]


class ChatInput(QPlainTextEdit):
    image_pasted = Signal(QImage)
    image_files_added = Signal(list)

    def canInsertFromMimeData(self, source: QMimeData) -> bool:  # noqa: N802 - Qt override
        return source.hasImage() or bool(image_files(source)) or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source: QMimeData) -> None:  # noqa: N802 - Qt override
        if files := image_files(source):
            self.image_files_added.emit(files)
            return
        if source.hasImage():
            image = source.imageData()
            if isinstance(image, QPixmap):
                image = image.toImage()
            if isinstance(image, QImage) and not image.isNull():
                self.image_pasted.emit(image)
                return
        super().insertFromMimeData(source)


class ChatImageDraft(QScrollArea):
    """A bounded row of thumbnails with removable images, grouped in send order."""

    changed = Signal()

    def __init__(self, image_path: Callable[[JsonObject], Path | None]) -> None:
        super().__init__()
        self.image_path = image_path
        self.groups: list[JsonObject] = []
        self.setObjectName("chatImageDraft")
        self.setFrameShape(QFrame.NoFrame)
        self.setWidgetResizable(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFixedHeight(98)
        self.hide()

    def add_uploads(self, images: list[JsonObject], label: str) -> None:
        group = next((g for g in self.groups if g["source"] == "upload" and g["label"] == label), None)
        if group is None:
            group = {"label": label, "source": "upload", "images": []}
            self.groups.append(group)
        group["images"].extend(images)
        self.label_uploads(group)
        self.redraw()

    @staticmethod
    def label_uploads(group: JsonObject) -> None:
        prefix = "本轮上传图 " if group["label"] == UPLOAD_GROUP else "图 "
        for index, image in enumerate(group["images"], 1):
            image["label"] = f"{prefix}{index}"

    def reuse(self, group: JsonObject) -> None:
        picked = deepcopy(group)
        if picked["source"] != "history":
            picked["label"] = "历史 · " + picked["label"]
        picked["source"] = "history"
        if picked not in self.groups:
            self.groups.append(picked)
            self.redraw()

    def clear(self) -> None:
        if self.groups:
            self.groups.clear()
            self.redraw()

    def remove_image(self, group_index: int, image_index: int) -> None:
        group = self.groups[group_index]
        del group["images"][image_index]
        if not group["images"]:
            del self.groups[group_index]
        elif group["source"] == "upload":
            self.label_uploads(group)
        self.redraw()

    def redraw(self) -> None:
        content = QWidget()
        row = QHBoxLayout(content)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SP[2])
        for group_index, group in enumerate(self.groups):
            column = QVBoxLayout()
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(theme.SP[1])
            heading = QLabel()
            heading.setTextFormat(Qt.PlainText)
            title = group["label"]
            heading.setText(heading.fontMetrics().elidedText(title, Qt.ElideRight, 150))
            heading.setToolTip(title)
            column.addWidget(heading)
            cards = QHBoxLayout()
            cards.setSpacing(theme.SP[1])
            for image_index, image in enumerate(group["images"]):
                cards.addWidget(self.image_card(image, group_index, image_index))
            column.addLayout(cards)
            row.addLayout(column)
        row.addStretch()
        previous = self.takeWidget()
        if previous is not None:
            previous.hide()
            previous.deleteLater()
        self.setWidget(content)
        self.setVisible(bool(self.groups))
        self.changed.emit()

    def image_card(self, image: JsonObject, group_index: int, image_index: int) -> QWidget:
        card = QWidget()
        layout = QHBoxLayout(card)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(1)
        photo = QLabel("无法读取")
        photo.setAlignment(Qt.AlignCenter)
        photo.setFixedSize(64, 42)
        photo.setToolTip(f"{image['label']} · {image['name']}")
        thumbnail = chat_thumbnail(image, self.image_path, QSize(64, 42))
        if not thumbnail.isNull():
            photo.setPixmap(thumbnail)
        layout.addWidget(photo)
        remove = QToolButton()
        remove.setIcon(icons.icon("close", theme.INK_600, 12))
        remove.setAutoRaise(True)
        remove.setAccessibleName(f"移除 {image['name']}")
        remove.setToolTip(remove.accessibleName())
        remove.clicked.connect(lambda: self.remove_image(group_index, image_index))
        layout.addWidget(remove, alignment=Qt.AlignTop)
        return card
