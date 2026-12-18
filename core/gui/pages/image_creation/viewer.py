"""Full-screen inspection of one image, independent of the workspace's result selection."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPixmap,
    QResizeEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.gui import icons, theme


class ImageCanvas(QWidget):
    """Keep zoom in physical pixels and pan in widget coordinates."""

    changed = Signal()
    MAX_ZOOM = 4.0

    def __init__(self, image: QPixmap) -> None:
        super().__init__()
        self.image = image
        self.zoom = 1.0
        self.offset = QPointF()
        self.drag_origin: QPointF | None = None
        self.fitting = True
        self.setMinimumSize(160, 100)

    def fit_scale(self) -> float:
        return min(1.0, self.devicePixelRatioF() * min(
            (self.width() - 24) / self.image.width(),
            (self.height() - 12) / self.image.height(),
        ))

    def image_rect(self) -> QRectF:
        factor = self.zoom / self.devicePixelRatioF()
        target = QRectF(0, 0, self.image.width() * factor, self.image.height() * factor)
        target.moveCenter(QRectF(self.rect()).center() + self.offset)
        return target

    def _constrain(self) -> None:
        target = self.image_rect()
        x = max(0.0, (target.width() - self.width()) / 2)
        y = max(0.0, (target.height() - self.height()) / 2)
        self.offset = QPointF(
            max(-x, min(x, self.offset.x())), max(-y, min(y, self.offset.y()))
        )
        self.setCursor(Qt.OpenHandCursor if x or y else Qt.ArrowCursor)
        self.update()

    def fit(self) -> None:
        self.fitting = True
        self.zoom = self.fit_scale()
        self.offset = QPointF()
        self._constrain()
        self.changed.emit()

    def zoom_to(self, scale: float, anchor: QPointF | None = None) -> None:
        if scale <= self.fit_scale():
            self.fit()
            return
        scale = min(self.MAX_ZOOM, scale)
        point = anchor - QRectF(self.rect()).center() if anchor is not None else QPointF()
        self.offset = point - (point - self.offset) * (scale / self.zoom)
        self.zoom = scale
        self.fitting = False
        self._constrain()
        self.changed.emit()

    def resizeEvent(self, event: QResizeEvent) -> None:
        if self.fitting:
            self.fit()
        else:
            self.zoom_to(self.zoom)

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            steps = max(-4.0, min(4.0, delta / 120))
            self.zoom_to(self.zoom * 1.25**steps, event.position())
        event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self.drag_origin = None
            if self.fitting:
                self.zoom_to(1.0, event.position())
            else:
                self.fit()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and not self.fitting:
            self.drag_origin = event.position() - self.offset
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self.drag_origin is not None and event.buttons() & Qt.LeftButton:
            self.offset = event.position() - self.drag_origin
            self._constrain()
            self.setCursor(Qt.ClosedHandCursor)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self.drag_origin = None
        self._constrain()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, self.zoom < 1.0)
        painter.drawPixmap(self.image_rect(), self.image, QRectF(self.image.rect()))
        painter.end()


class ImageViewer(QDialog):
    def __init__(self, parent: QWidget, image: QPixmap, kind: str, name: str) -> None:
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint)
        self.setObjectName("ImageViewer")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(f"{kind} · {name}")
        self.setModal(True)
        self.setScreen(parent.screen())
        self.canvas = ImageCanvas(image)
        self.canvas.setAccessibleName(f"{kind} {name}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        header = QHBoxLayout()
        header.setContentsMargins(20, 8, 14, 8)
        header.setSpacing(10)
        mark = QLabel()
        mark.setPixmap(icons.pixmap("image", theme.CANVAS, 18))
        header.addWidget(mark)
        header.addWidget(QLabel(kind))
        metadata = QLabel(f"{name}      │      {image.width()} × {image.height()}")
        metadata.setObjectName("ViewerMetadata")
        header.addWidget(metadata)
        header.addStretch()
        self.close_button = self._button("×", "关闭大图 (Esc)")
        self.close_button.setObjectName("ViewerClose")
        self.close_button.clicked.connect(self.reject)
        header.addWidget(self.close_button)
        layout.addLayout(header)
        layout.addWidget(self.canvas, 1)

        toolbar = QWidget()
        toolbar.setObjectName("ViewerTools")
        bar = QHBoxLayout(toolbar)
        bar.setContentsMargins(5, 5, 5, 5)
        bar.setSpacing(3)
        self.minus = self._button("−", "缩小 (-)")
        self.plus = self._button("＋", "放大 (+)")
        self.percent = QLabel()
        self.percent.setFixedWidth(48)
        self.percent.setAlignment(Qt.AlignCenter)
        self.actual = self._button("1:1", "原始尺寸 (1)")
        self.fit_button = self._button("适应窗口", "适应窗口 (0)")
        self.actual.setCheckable(True)
        self.fit_button.setCheckable(True)
        self.minus.clicked.connect(lambda: self.canvas.zoom_to(self.canvas.zoom / 1.25))
        self.plus.clicked.connect(lambda: self.canvas.zoom_to(self.canvas.zoom * 1.25))
        self.actual.clicked.connect(lambda: self.canvas.zoom_to(1.0))
        self.fit_button.clicked.connect(self.canvas.fit)
        for control in (self.minus, self.percent, self.plus, QLabel("│"), self.actual, self.fit_button):
            bar.addWidget(control)
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 14, 0, 14)
        footer.addStretch()
        footer.addWidget(toolbar)
        footer.addStretch()
        layout.addLayout(footer)
        self.canvas.changed.connect(self._update_controls)
        self.canvas.fit()

    @staticmethod
    def _button(text: str, title: str) -> QPushButton:
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.setCursor(Qt.PointingHandCursor)
        button.setToolTip(title)
        button.setAccessibleName(title)
        return button

    def _update_controls(self) -> None:
        self.percent.setText(f"{self.canvas.zoom:.0%}")
        self.minus.setEnabled(not self.canvas.fitting)
        self.plus.setEnabled(self.canvas.zoom < self.canvas.MAX_ZOOM)
        self.fit_button.setChecked(self.canvas.fitting)
        self.actual.setChecked(not self.canvas.fitting and self.canvas.zoom == 1)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        buttons = {
            Qt.Key_Plus: self.plus, Qt.Key_Equal: self.plus, Qt.Key_Minus: self.minus,
            Qt.Key_0: self.fit_button, Qt.Key_1: self.actual,
        }
        if event.key() in buttons:
            buttons[event.key()].click()
        else:
            super().keyPressEvent(event)
