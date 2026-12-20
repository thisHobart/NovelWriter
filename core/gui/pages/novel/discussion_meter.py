"""作品累计用量和下一次讨论请求的容量估算。"""
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

from core.generation.discussion_context import DEFAULT_DISCUSSION_CONTEXT_TOKENS
from core.gui import theme


class _CapacityRing(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(16, 16)
        self.fraction = 0.0

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        circle = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        painter.setPen(QPen(QColor(theme.LINE_STRONG), 1.5))
        painter.drawEllipse(circle)
        if self.fraction:
            pen = QPen(QColor(theme.INK_600), 1.5)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.drawArc(circle, 90 * 16, -max(1, round(360 * 16 * self.fraction)))


class DiscussionMeter(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.usage = QLabel()
        self.usage.setObjectName("Tertiary")
        self.ring = _CapacityRing()
        self.capacity = QLabel()
        self.capacity.setObjectName("Tertiary")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SP[1])
        row.addWidget(self.usage)
        row.addSpacing(theme.SP[2])
        row.addWidget(self.ring)
        row.addWidget(self.capacity)

    def set_usage(self, total: int, missing: int) -> None:
        suffix = "（不含缺失）" if missing else ""
        self.usage.setText(f"作品累计 {total:,} Token{suffix}")
        detail = "当前作品的生成与讨论实测 Token 总量。"
        if missing:
            detail += f"有 {missing:,} 次请求缺少实测用量。"
        self.usage.setToolTip(detail)

    def set_capacity(self, estimated: int, *, awaiting_access: bool = False) -> None:
        limit = DEFAULT_DISCUSSION_CONTEXT_TOKENS
        fraction = estimated / limit
        self.capacity.setText(f"约 {estimated:,} / {limit // 1000}K")
        scope = "允许本轮查阅后首个请求" if awaiting_access else "当前会话下次首请求"
        detail = (f"{scope}的输入估算，占默认上下文的 {fraction:.1%}。"
                  f"输入和输出共享 {limit:,} Token。")
        self.capacity.setToolTip(detail)
        self.ring.setToolTip(detail)
        self.ring.setAccessibleName(detail)
        self.ring.fraction = min(1.0, fraction)
        self.ring.update()
