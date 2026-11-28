"""Project image search settings and non-blocking incremental sync."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.common.cancellation import CancelToken
from core.common.locks import Timeout
from core.gui.task_runner import TaskRunner
from core.short_video.v2.image_search import (
    ProjectImageSearch,
    save_search_settings,
    search_settings,
)

if TYPE_CHECKING:
    from .workbench import Workbench


class ImageSearchSync(QObject):
    status = Signal(str)

    def __init__(self, workbench: Workbench) -> None:
        super().__init__(workbench)
        self.workbench = workbench
        self.runner = TaskRunner()
        self.timer = QTimer(self)
        self.timer.setInterval(10000)
        self.timer.timeout.connect(self.request)
        self.summary = ""
        self.pending = False
        self.retry = False

    def start(self) -> None:
        self.timer.start()
        self.images_saved()

    def stop(self) -> None:
        self.timer.stop()
        self.pending = self.retry = False
        self.runner.cancel_current()

    def reconfigure(self) -> None:
        self.runner.cancel_current()
        self.request(manual=True)

    def images_saved(self) -> None:
        if self.timer.isActive() and self.runner.busy:
            self.pending = True
        else:
            self.request()

    def request(self, *, manual: bool = False) -> None:
        if not self.timer.isActive() and not manual:
            return
        if self.runner.busy:
            if manual:
                self.pending = self.retry = True
            return
        project = self.workbench.output_dir
        model = self.workbench.model()
        transport = self.workbench.transport
        search = ProjectImageSearch(project)

        token = CancelToken()

        def work() -> dict:
            try:
                return search.sync(
                    model, token=token, retry_recognition=manual, transport=transport
                )
            except Timeout:
                return {"warning": "另一个窗口正在同步图片"}

        def finished() -> None:
            if self.pending:
                retry = self.retry
                self.pending = self.retry = False
                self.request(manual=retry)

        def success(result: dict) -> None:
            if self.workbench.output_dir != project:
                return
            summary = f"已索引 {result['count']} 张图片" if "count" in result else ""
            if result.get("pending"):
                summary += f"，{result['pending']} 张等待画面识别"
            if result.get("warning"):
                summary = "\n".join(filter(None, (summary, result["warning"])))
            self.show(summary)

        if manual:
            self.show("正在同步图片…")
        self.runner.run(
            work,
            cancel_token=token,
            on_success=success,
            on_done=finished,
            on_error=lambda error: (
                self.show(f"图片同步失败：{error}")
                if self.workbench.output_dir == project
                else None
            ),
        )

    def show(self, summary: str) -> None:
        if self.summary != summary:
            self.summary = summary
            self.status.emit(summary)


def add_image_search_settings(workbench: Workbench, layout: QVBoxLayout, parent: QWidget) -> None:
    search = ProjectImageSearch(workbench.output_dir)
    settings = search_settings(search.media)
    layout.addWidget(QLabel("本项目图库"))
    library = QLineEdit(str(search.media.root / "images"))
    library.setReadOnly(True)
    layout.addWidget(library)
    layout.addWidget(QLabel("待同步素材目录"))
    row = QHBoxLayout()
    directory = QLineEdit(settings["directory"])
    directory.setPlaceholderText("选择手动存放图片的文件夹")
    row.addWidget(directory, 1)
    browse = QPushButton("选择目录…")
    row.addWidget(browse)
    layout.addLayout(row)

    def choose_directory() -> None:
        path = QFileDialog.getExistingDirectory(
            parent, "选择待同步的素材目录", directory.text() or workbench.output_dir
        )
        if path:
            directory.setText(path)

    browse.clicked.connect(choose_directory)
    mode = QComboBox()
    mode.addItem("文件名和标签", False)
    mode.addItem("文件名和画面", True)
    mode.setCurrentIndex(int(settings["visual"]))
    mode.setToolTip("画面识别使用当前聊天模型和图片缩略图")
    actions = QHBoxLayout()
    actions.addWidget(mode, 1)
    sync = QPushButton("同步图片")
    actions.addWidget(sync)
    layout.addLayout(actions)
    status = QLabel(workbench.image_search_sync.summary)
    status.setTextFormat(Qt.PlainText)
    status.setWordWrap(True)
    layout.addWidget(status)
    workbench.image_search_sync.status.connect(status.setText)

    def save_and_sync() -> None:
        save_search_settings(search.media, directory.text().strip(), mode.currentData())
        workbench.image_search_sync.reconfigure()

    sync.clicked.connect(lambda: workbench.perform(save_and_sync))
