# -*- coding: utf-8 -*-
"""主窗：当前功能的侧栏 + 功能页面 + 底部状态栏。

按需加载工作区，通过 core.gui.feature 转交切换、停止和关闭请求。
"""
from __future__ import annotations

from typing import Dict, Optional

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from core.gui import icons, theme
from core.gui.feature import Feature
from core.gui.pages.novel.workspace import NovelWorkspace
from core.gui.widgets import AppStatusBar


class WorkspaceHost:
    """后台回调始终写入发起任务的工作区。"""

    def __init__(self, window: MainWindow) -> None:
        self.status = AppStatusBar()
        self.open_feature = window.open_feature
        self.model_settings_saved = window.model_settings_saved


class MainWindow(QMainWindow):
    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("小说创作")
        self.setMinimumSize(*theme.MIN_WINDOW)
        self.resize(1440, 900)

        root = QWidget()
        root.setObjectName("Root")
        root.setAttribute(Qt.WA_StyledBackground, True)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        header = QWidget()
        header.setObjectName("Header")
        header.setFixedHeight(48)
        top = QHBoxLayout(header)
        top.setContentsMargins(18, 0, 18, 0)
        mark = QLabel()
        mark.setPixmap(self.windowIcon().pixmap(28, 28))
        top.addWidget(mark)
        top.addSpacing(12)
        self.navigation = QTabBar()
        self.navigation.setExpanding(False)
        self.navigation.setObjectName("WorkspaceTabs")
        for key, title in (("novel", "小说创作"), ("video", "短视频脚本"), ("image", "图片创作")):
            index = self.navigation.addTab(icons.icon(key), title)
            self.navigation.setTabData(index, key)
        top.addWidget(self.navigation)
        top.addStretch()
        layout.addWidget(header)
        self._outer = QHBoxLayout()
        layout.addLayout(self._outer, 1)
        self._outer.setContentsMargins(0, 0, 0, 0)
        self._outer.setSpacing(0)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)
        self.stack = QStackedWidget()
        right_layout.addWidget(self.stack, 1)
        self._bars = QStackedWidget()
        self._bars.setFixedHeight(theme.STATUSBAR_HEIGHT)
        right_layout.addWidget(self._bars)
        self._outer.addWidget(right, 1)
        self.setCentralWidget(root)
        self._mode = "novel"
        self.features: Dict[str, Feature] = {}
        self.novel = NovelWorkspace(WorkspaceHost(self))
        self.video = None   # Opened the first time it is asked for.
        self.image = None
        self._add_feature("novel", self.novel)
        self.novel.enter()
        self.navigation.currentChanged.connect(self._navigate)

    def _navigate(self, index: int) -> None:
        self.open_feature(self.navigation.tabData(index))
        self._sync_tabs()  # The current workspace can refuse a switch.

    def _sync_tabs(self) -> None:
        with QSignalBlocker(self.navigation):
            for i in range(self.navigation.count()):
                if self.navigation.tabData(i) == self._mode:
                    self.navigation.setCurrentIndex(i)
                    self.setWindowTitle(self.navigation.tabText(i))

    @property
    def current(self) -> Feature:
        return self.features[self._mode]

    @property
    def status(self) -> AppStatusBar:
        return self._bars.currentWidget()

    def _add_feature(self, name: str, feature: Feature) -> None:
        self.features[name] = feature
        self.stack.addWidget(feature)
        bar = feature.host.status
        self._bars.addWidget(bar)
        bar.cancel_requested.connect(lambda: feature.cancel_selected(bar.selected_task()))
        if feature.side_panel is not None:
            self._outer.insertWidget(0, feature.side_panel)
            feature.side_panel.setVisible(name == self._mode)

    # ================================================== 功能之间（见 core.gui.feature）
    def open_feature(self, name: str) -> None:
        if name not in {"novel", "video", "image"} or name == self._mode:
            return
        if not self.current.can_leave():
            return
        if name == "image" and self.image is None:
            from core.gui.pages.image_creation.workspace import ImageWorkspace

            self.image = ImageWorkspace(WorkspaceHost(self))
            self._add_feature("image", self.image)
        if name == "video" and self.video is None:
            from core.gui.pages.short_video.workbench import Workbench

            # On first use the short video starts with the novel's model service.
            host = WorkspaceHost(self)
            self.video = Workbench.open(host, inherit_model=self.novel.selected_model())
            if self.video is None:
                self.status.show_notice("error", "无法打开短视频项目", host.status.context())
                host.status.deleteLater()
                return
            self._add_feature("video", self.video)
        self._mode = name
        self._sync_tabs()
        for key, feature in self.features.items():
            if feature.side_panel is not None:
                feature.side_panel.setVisible(key == name)
        self.stack.setCurrentWidget(self.current)
        self._bars.setCurrentWidget(self.current.host.status)
        self.current.enter()

    def model_settings_saved(self) -> None:
        for feature in self.features.values():
            feature.model_settings_changed()

    # ================================================== 关闭
    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if any(feature.busy for feature in self.features.values()):
            answer = QMessageBox.question(
                self, "仍有任务在运行", "退出会停止所有工作区的本地任务。确定要退出吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                event.ignore()
                return
        for feature in (self.image, self.novel, self.video):
            if feature is not None and not feature.can_close():
                event.ignore()
                return
        for feature in self.features.values():
            if feature.busy:
                feature.cancel_all()
        event.accept()
