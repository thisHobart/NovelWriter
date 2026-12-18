"""小说侧栏。导航只表示当前页面，与材料是否存在无关。"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.common.api_providers import PROVIDER_LABELS, configuration_status
from core.generation.novel import STAGES
from core.gui import theme
from core.gui.widgets import IconLabel, hline, secondary_button, section_label


class StepRail(QWidget):
    step_selected = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("Rail")
        self.setFixedWidth(theme.RAIL_WIDTH)
        self.setAttribute(Qt.WA_StyledBackground)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 20, 16, 18)
        layout.setSpacing(12)

        self.work_title = QLabel()
        self.work_title.setObjectName("AppName")
        self.work_title.setTextFormat(Qt.PlainText)
        layout.addWidget(self.work_title)
        files = QHBoxLayout()
        self.new_button = secondary_button("新建", "plus")
        self.open_button = secondary_button("打开", "folder")
        files.addWidget(self.new_button)
        files.addWidget(self.open_button)
        files.addStretch()
        layout.addLayout(files)
        layout.addSpacing(4)
        layout.addWidget(hline())
        layout.addWidget(section_label("创作流程"))

        group = QButtonGroup(self)
        steps = QVBoxLayout()
        steps.setSpacing(4)
        self.rows: dict[str, QPushButton] = {}
        for index, (key, title) in enumerate(STAGES.items(), 1):
            row = QPushButton(f"{index}     {title}")
            row.setObjectName("NovelStep")
            row.setAccessibleName(title)
            row.setCursor(Qt.PointingHandCursor)
            row.setCheckable(True)
            row.setFixedHeight(42)
            group.addButton(row)
            row.clicked.connect(lambda _checked, stage=key: self.step_selected.emit(stage))
            steps.addWidget(row)
            self.rows[key] = row
        layout.addLayout(steps)
        layout.addStretch()
        layout.addWidget(hline())

        services = QHBoxLayout()
        services.addWidget(section_label("模型服务"), 1)
        self.config_button = secondary_button("配置")
        services.addWidget(self.config_button)
        layout.addLayout(services)
        self.model_combo = QComboBox()
        self.model_combo.setAccessibleName("模型服务")
        for key, label in PROVIDER_LABELS.items():
            self.model_combo.addItem(label, key)
        layout.addWidget(self.model_combo)
        self.key_status = IconLabel("", size=9)
        layout.addWidget(self.key_status)

    def set_work_title(self, title: str) -> None:
        title = title.strip() or "未命名作品"
        self.work_title.setText(self.work_title.fontMetrics().elidedText(
            title, Qt.ElideRight, self.width() - 34))
        self.work_title.setToolTip(title)

    def refresh_model(self) -> None:
        try:
            ok, detail = configuration_status(self.model_combo.currentData())
        except OSError as exc:
            ok, detail = False, f"无法读取配置：{exc}"
        label = detail if ok else "配置不完整"
        self.key_status.set_state("dot", theme.SUCCESS if ok else theme.WARN,
                                  self.fontMetrics().elidedText(label, Qt.ElideRight, 185))
        self.key_status.setToolTip(detail)
        self.model_combo.setToolTip(detail)
