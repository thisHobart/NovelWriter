"""Live image candidates and confirmation inside the conversation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QToolButton,
    QVBoxLayout,
)

from core.gui import theme
from core.short_video.v2.contracts import JsonObject
from core.short_video.v2.frame_agent import FRAME_LABELS
from core.short_video.v2.image_search import FRAME_ROLES
from core.short_video.v2.media_repository import MediaRepository
from core.short_video.v2.models import WorkspaceError


def thumbnail_pixmap(media: MediaRepository, item: JsonObject) -> QPixmap:
    thumbnail = item.get("thumbnail", "")
    if thumbnail and Path(thumbnail).name == thumbnail:
        return QPixmap(str(media.resolve(f"image_thumbnails/{thumbnail}")))
    return QPixmap()


class FrameSearchCard(QFrame):
    def __init__(
        self,
        output_dir: str,
        card: JsonObject,
        *,
        enabled: bool = False,
        apply: Callable[[JsonObject], None] | None = None,
        choices: JsonObject | None = None,
    ) -> None:
        super().__init__()
        self.setObjectName("frameSearchCard")
        self.setStyleSheet(
            f"#frameSearchCard {{ background:{theme.CANVAS}; border:1px solid {theme.LINE}; border-radius:8px; }}"
            f"QToolButton:checked {{ border:2px solid {theme.ACCENT}; border-radius:4px; }}"
        )
        self.selections = dict(card["bindings"]) if choices is None else choices
        self.required = card["bindings"].keys()
        state = card["state"]
        self.apply_button = QPushButton("应用到首尾帧") if state == "ready" else None
        self.may_apply = enabled
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        status = {
            "searching": f"正在查找{FRAME_LABELS.get(card.get('searching_slot'), '')}图片…",
            "results": "查图结果",
            "ready": "首尾帧方案 · 待应用",
            "applied": "首尾帧已应用",
        }[state]
        media = MediaRepository(output_dir)
        if shown := card.get("shot_images"):
            self.show_shot_images(layout, media, shown)
            if not card["candidates"] and state == "results":
                self.plain = f"第 {shown['shot_number']} 镜用图"
                return
        self.plain = status
        layout.addWidget(QLabel(status))
        for role in FRAME_ROLES:
            if role not in card["candidates"]:
                continue
            images = card["candidates"][role]
            names = Counter(image["name"] for image in images)
            selected = next(
                (image for image in images if image["image_id"] == self.selections.get(role)), None
            )
            if state == "ready" and choices is None and selected and names[selected["name"]] > 1:
                self.selections.pop(role, None)
                selected = None
            detail = f"{len(images)} 张候选" if images else "未找到候选"
            if selected:
                detail = selected["name"]
            elif images and state == "ready" and role in self.required:
                detail = "请选择候选"
            label = QLabel(f"{FRAME_LABELS[role]} · {detail}")
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label)
            if not images:
                continue
            row = QHBoxLayout()
            row.setSpacing(4)
            group = QButtonGroup(self)
            for image in images:
                button = QToolButton()
                button.setFixedSize(40, 40)
                button.setIconSize(QSize(36, 36))
                pixmap = thumbnail_pixmap(media, image)
                if not pixmap.isNull():
                    button.setIcon(QIcon(pixmap))
                if button.icon().isNull():
                    button.setText("图")
                button.setToolTip(
                    "\n".join(
                        filter(
                            None,
                            (
                                image["name"],
                                image.get("location", ""),
                                image.get("summary", ""),
                            ),
                        )
                    )
                )
                button.setAccessibleName(f"{FRAME_LABELS[role]}候选 {image['name']}")
                button.setCheckable(True)
                button.setChecked(self.selections.get(role) == image["image_id"])
                group.addButton(button)
                button.setEnabled(state == "ready" and role in self.required)
                button.clicked.connect(
                    lambda _checked, slot=role, item=image, title=label: self.choose(
                        slot, item, title
                    )
                )
                row.addWidget(button)
            row.addStretch(1)
            layout.addLayout(row)
        if self.apply_button is not None:
            layout.addWidget(self.apply_button, alignment=Qt.AlignLeft)
            self.error = QLabel()
            self.error.setTextFormat(Qt.PlainText)
            self.error.setWordWrap(True)
            self.error.hide()
            layout.addWidget(self.error)
            self.apply_button.clicked.connect(lambda: self.apply_selection(apply))
            self.update_apply()

    def show_shot_images(
        self, layout: QVBoxLayout, media: MediaRepository, shown: JsonObject
    ) -> None:
        heading = QLabel(f"第 {shown['shot_number']} 镜用图")
        layout.addWidget(heading)
        if not shown["slots"]:
            layout.addWidget(QLabel("当前工作流没有图片槽位"))
        slots = sorted(
            shown["slots"],
            key=lambda slot: {"first_frame": 0, "last_frame": 1}.get(slot["role"], 2),
        )
        for slot in slots:
            row = QHBoxLayout()
            caption = slot["label"]
            if slot["role"] == "reference":
                caption = "参考图 · " + (slot["reference"] or caption)
            pixmap = thumbnail_pixmap(media, slot)
            status = "未选择" if slot["status"] == "unselected" else slot.get("name", "图片不可用")
            if slot["status"] != "unselected":
                thumb = QLabel()
                thumb.setObjectName("shotImageThumbnail")
                thumb.setFixedSize(64, 48)
                thumb.setAlignment(Qt.AlignCenter)
                thumb.setAccessibleName(caption)
                if not pixmap.isNull():
                    thumb.setPixmap(
                        pixmap.scaled(64, 48, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    )
                elif slot["status"] == "selected":
                    status += "（缩略图不可用）"
                row.addWidget(thumb)
            if slot["status"] == "unavailable" and slot.get("name"):
                status += "（文件不可用）"
            label = QLabel(f"{caption}\n{status}")
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            row.addWidget(label, 1)
            layout.addLayout(row)

    def choose(self, role: str, image: JsonObject, label: QLabel) -> None:
        self.selections[role] = image["image_id"]
        label.setText(f"{FRAME_LABELS[role]} · {image['name']}")
        self.update_apply()

    def update_apply(self) -> None:
        if self.apply_button is not None:
            self.apply_button.setEnabled(self.may_apply and self.required <= self.selections.keys())
            self.apply_button.setToolTip("" if self.may_apply else "回到原镜头和工作流后可应用")

    def apply_selection(self, apply: Callable[[JsonObject], None] | None) -> None:
        if apply is None:
            return
        try:
            apply({role: self.selections[role] for role in self.required})
        except (WorkspaceError, OSError) as exc:
            self.error.setText(str(exc))
            self.error.show()
