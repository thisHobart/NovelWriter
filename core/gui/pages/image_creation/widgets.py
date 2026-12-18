"""Controls local to image creation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core.gui import icons, theme
from core.gui.task_runner import TaskRunner
from core.gui.widgets.controls import primary_button, secondary_button
from core.image_creation.service import ImageService, Picture, address


def label(text: str, style: str = "CardTitle") -> QLabel:
    result = QLabel(text)
    result.setObjectName(style)
    result.setTextFormat(Qt.PlainText)
    return result


def action(text: str, callback: Callable, icon: str | None = None,
           *, quiet: bool = False, primary: bool = False) -> QPushButton:
    button = (primary_button if primary else secondary_button)(text, icon)
    if quiet:
        button.setProperty("variant", "ghost")
    button.clicked.connect(callback)
    return button


def row(*items: QWidget | None) -> QHBoxLayout:
    layout = QHBoxLayout()
    layout.setSpacing(6)
    for item in items:
        if item is None:
            layout.addStretch()
        else:
            layout.addWidget(item)
    return layout


def pixmap(picture: Picture) -> QPixmap:
    result = QPixmap()
    result.loadFromData(picture.data)
    return result


def strip(size: QSize) -> QListWidget:
    widget = QListWidget()
    widget.setObjectName("ImageStrip")
    widget.setFlow(QListView.LeftToRight)
    widget.setWrapping(False)
    widget.setViewMode(QListView.IconMode)
    widget.setMovement(QListView.Static)
    widget.setResizeMode(QListView.Adjust)
    widget.setHorizontalScrollMode(QListView.ScrollPerPixel)
    widget.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    widget.setIconSize(size)
    widget.setSpacing(3)
    widget.setFixedHeight(size.height() + 58)
    return widget


class PictureGrid(QWidget):
    """Input positions start at one, just like the workflow's picture references."""

    browse = Signal()
    dropped = Signal(list)
    preview = Signal(int)
    insert = Signal(int)
    remove = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("PictureGrid")
        self.setAttribute(Qt.WA_StyledBackground)
        self.setAcceptDrops(True)
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(5, 5, 5, 5)
        self.grid.setSpacing(6)
        for column in range(3):
            self.grid.setColumnStretch(column, 1)

    def populate(self, pictures: list[Picture | None], thumbnail: Callable[[Picture], QPixmap]) -> None:
        while self.grid.count():
            old = self.grid.takeAt(0).widget()
            old.hide()
            old.deleteLater()
        for index, picture in enumerate(pictures):
            number = index + 1
            if picture is None:
                empty = len(pictures) == 1
                caption = "添加底图" if index == 0 else "添加参考图"
                if empty:
                    caption = "点击或拖入图片"
                add = QToolButton()
                add.setText(caption)
                add.setIcon(icons.icon("plus", theme.ACCENT, 24))
                add.setIconSize(QSize(24, 24))
                add.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
                add.setCursor(Qt.PointingHandCursor)
                add.clicked.connect(lambda: self.browse.emit())
                add.setObjectName("PictureAdd")
                add.setFixedHeight(98)
                add.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                self.grid.addWidget(add, index // 3, index % 3, 1, 3 if empty else 1)
                continue
            card = QWidget()
            card.setObjectName(f"picture{number}")
            layout = QGridLayout(card)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(2)
            image = action("", lambda checked=False, n=number: self.preview.emit(n))
            image.setObjectName("PictureThumbnail")
            image.setAccessibleName(f"预览 picture{number}")
            image.setToolTip(f"{picture.name} · {picture.width} × {picture.height}")
            image.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            image.setFixedHeight(72)
            image.setIcon(QIcon(thumbnail(picture)))
            image.setIconSize(QSize(80, 64))
            layout.addWidget(image, 0, 0)
            remove = action("×", lambda checked=False, n=number: self.remove.emit(n))
            remove.setObjectName("PictureRemove")
            remove.setFixedSize(21, 21)
            remove.setAccessibleName(f"移除 picture{number}")
            layout.addWidget(remove, 0, 0, Qt.AlignTop | Qt.AlignRight)
            link = action(f"picture{number}", lambda checked=False, n=number: self.insert.emit(n))
            link.setObjectName("PictureLink")
            link.setFixedHeight(24)
            link.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            link.setToolTip(f"在修改要求中插入 <Picture {number}>")
            layout.addWidget(link, 1, 0)
            self.grid.addWidget(card, index // 3, index % 3)

    def _highlight(self, active: bool) -> None:
        self.setProperty("dragging", active)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        urls = event.mimeData().urls()
        if (self.isEnabled() and event.possibleActions() & Qt.CopyAction and urls
                and all(url.isLocalFile() for url in urls)):
            self._highlight(True)
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._highlight(False)
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self._highlight(False)
        urls = event.mimeData().urls()
        if not self.isEnabled() or not urls or not all(url.isLocalFile() for url in urls):
            event.ignore()
            return
        event.setDropAction(Qt.CopyAction)
        event.accept()
        self.dropped.emit([url.toLocalFile() for url in urls])


def explain(exc: BaseException) -> str:
    if isinstance(exc, httpx.ConnectError):
        return "无法连接 ComfyUI，请检查服务地址和运行状态"
    if isinstance(exc, httpx.TimeoutException):
        return "ComfyUI 请求超时"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"ComfyUI 返回 HTTP {exc.response.status_code}"
    return str(exc) or type(exc).__name__


class ConfigDialog(QDialog):
    def __init__(self, parent: QWidget, url: str, service: ImageService) -> None:
        super().__init__(parent)
        self.setWindowTitle("工作流配置")
        self.resize(460, 310)
        self.runner = TaskRunner()
        self.service = service
        self.checked = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(10)
        layout.addWidget(label("ComfyUI 服务地址"))
        self.url = QLineEdit(url)
        layout.addWidget(self.url)
        layout.addWidget(label("图片工作流"))
        workflow = QComboBox()
        workflow.addItem("MiniMax H3 Image · 16 GB")
        layout.addWidget(workflow)
        layout.addWidget(label("文生图与多图编辑  ·  最多 10 张输入图  ·  LCM 6 步", "Secondary"))
        self.info = label("检查仅核对服务、节点和模型，不生成图片。", "Secondary")
        self.info.setWordWrap(True)
        layout.addWidget(self.info, 1)
        self.url.textChanged.connect(lambda: self.info.setText("地址已修改，请重新检查"))
        self.check = action("检查连接与工作流", self.probe, "refresh")
        self.save = action("保存配置", self.accept, primary=True)
        layout.addLayout(row(self.check, None, action("取消", self.reject), self.save))

    def probe(self) -> None:
        try:
            url = address(self.url.text())
        except ValueError as exc:
            self.info.setText(str(exc))
            return
        self.checked = ""
        self.info.setText("正在检查服务、节点和模型…")

        def success(_: object) -> None:
            self.checked = url
            self.info.setText("工作流可用，已找到所需节点和模型。")

        self.runner.run(lambda: asyncio.run(self.service.check(url)),
                        disable=[self.check, self.url, self.save], on_success=success,
                        on_error=lambda e: self.info.setText(explain(e)))

    def accept(self) -> None:
        try:
            address(self.url.text())
        except ValueError as exc:
            self.info.setText(str(exc))
            return
        super().accept()


def details(parent: QWidget, title: str, text: str) -> None:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(720, 540)
    layout = QVBoxLayout(dialog)
    editor = QPlainTextEdit(text)
    editor.setReadOnly(True)
    layout.addWidget(editor)
    buttons = QDialogButtonBox(QDialogButtonBox.Close)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.exec()


class Preview(QWidget):
    """Fit without cropping. While comparing, drag to reveal the original."""

    def __init__(self) -> None:
        super().__init__()
        self.image = QPixmap()
        self.original = QPixmap()
        self.fraction = 0.5
        self.setMinimumHeight(180)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("图片预览，开启对比后可拖动分隔线或使用左右方向键")

    def show_picture(self, picture: Picture | None) -> None:
        self.image = pixmap(picture) if picture else QPixmap()
        self.compare(None)

    def compare(self, original: Picture | None) -> None:
        self.original = pixmap(original) if original else QPixmap()
        self.fraction = 0.5
        self.setCursor(Qt.SplitHCursor if original else Qt.ArrowCursor)
        self.update()

    def zoom(self) -> None:
        if self.image.isNull():
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("原图预览 · 100%")
        dialog.resize(1000, 700)
        layout = QVBoxLayout(dialog)
        scroll = QScrollArea()
        scroll.setAlignment(Qt.AlignCenter)
        view = QLabel()
        view.setPixmap(self.image)
        view.adjustSize()
        scroll.setWidget(view)
        layout.addWidget(scroll)
        dialog.exec()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        self.zoom()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self.original.isNull():
            self.fraction = max(0.0, min(1.0, event.position().x() / self.width()))
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if event.buttons() & Qt.LeftButton:
            self.mousePressEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self.original.isNull() and event.key() in (Qt.Key_Left, Qt.Key_Right):
            delta = .05 if event.key() == Qt.Key_Right else -.05
            self.fraction = min(1., max(0., self.fraction + delta))
            self.update()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(theme.RAIL))
        painter.drawRoundedRect(self.rect(), 6, 6)
        if self.image.isNull():
            center = self.rect().center()
            painter.drawPixmap(center.x()-24, center.y()-55, icons.pixmap("image", theme.INK_400, 48))
            painter.setPen(QColor(theme.INK_600))
            painter.drawText(self.rect().translated(0, 19), Qt.AlignCenter,
                             "填写画面描述生成图片，或打开本地图片开始编辑")
        else:
            def fit(image: QPixmap) -> None:
                target = QRect()
                target.setSize(image.size().scaled(self.size(), Qt.KeepAspectRatio))
                target.moveCenter(self.rect().center())
                painter.drawPixmap(target, image)

            fit(self.image)
            if not self.original.isNull():
                x = round(self.fraction * self.width())
                painter.setClipRect(0, 0, x, self.height())
                painter.fillRect(self.rect(), QColor(theme.RAIL))
                fit(self.original)
                painter.setClipping(False)
                painter.setPen(QPen(QColor(theme.CANVAS), 2))
                painter.drawLine(x, 0, x, self.height())
                painter.setBrush(QColor(theme.ACCENT))
                painter.drawEllipse(x-16, self.height()//2-16, 32, 32)
                painter.drawText(QRect(x-16, self.height()//2-16, 32, 32), Qt.AlignCenter, "‹  ›")
        painter.end()
