"""Image creation workspace. No project, LLM or storyboard is required."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QSettings, QSignalBlocker, QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QIcon, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core.common.cancellation import CancelToken
from core.gui import icons
from core.gui.feature import FeatureHost
from core.gui.task_runner import TaskRunner
from core.gui.widgets.status_bar import TaskText
from core.image_creation.service import (
    DEFAULT_URL,
    ImageService,
    Inputs,
    Job,
    Picture,
    address,
)
from core.image_creation.workflow import MAX_IMAGES, PICTURE, RATIOS

from .viewer import ImageViewer
from .widgets import (
    ConfigDialog,
    PictureGrid,
    Preview,
    action,
    details,
    explain,
    label,
    pixmap,
    row,
    strip,
)

IMAGE_FILTER = "图片 (*.png *.jpg *.jpeg *.webp)"


def choice(text: str, group: QButtonGroup, icon: str = "") -> QPushButton:
    button = QPushButton(text)
    if icon:
        button.setIcon(icons.icon(icon))
    button.setProperty("imageChoice", True)
    button.setCheckable(True)
    group.addButton(button)
    return button


def picture_item(pic: Picture, title: str) -> QListWidgetItem:
    item = QListWidgetItem(QIcon(thumbnail(pic)), title)
    item.setToolTip(f"{pic.name} · {pic.width} × {pic.height}")
    return item


@lru_cache(maxsize=10)
def thumbnail(pic: Picture) -> QPixmap:
    return pixmap(pic).scaled(248, 150, Qt.KeepAspectRatio, Qt.SmoothTransformation)


class ImageWorkspace(QWidget):
    side_panel = None

    def __init__(self, host: FeatureHost) -> None:
        super().__init__()
        self.host = host
        self.settings = QSettings("NovelWriter", "ImageCreation")
        self.url = self.settings.value("comfy_url", DEFAULT_URL, type=str)
        self.runner = TaskRunner()
        self.service = ImageService()
        self.runner.progress.connect(self.update_progress)
        self.base: Picture | None = None
        self.refs: list[Picture] = []
        self.results: list[Job] = []
        self.result_number = 0
        self.last: Job | None = None
        self.pending: list[Job] = []
        self.renumbered = False
        self.log: list[str] = []
        layout = QHBoxLayout(self)
        layout.setSpacing(0)
        layout.setContentsMargins(0, 0, 0, 0)
        self.panel = QWidget()
        self.panel.setObjectName("ImagePanel")
        self.panel.setAttribute(Qt.WA_StyledBackground)
        self.panel.setFixedWidth(352)
        layout.addWidget(self.panel)
        self._controls()
        layout.addLayout(self._results(), 1)
        self.set_mode(False)
        self.select_result()

    @property
    def busy(self) -> bool:
        return self.runner.busy

    def enter(self) -> None:
        if self.busy or self.last is not None:
            return
        self.host.status.set_idle(self.url, f"本次创作 {len(self.results)} 张")
        if self.pending:
            self.host.status.set_blocked("图片任务待确认", "可查询原任务，无需重新生成")

    def can_leave(self) -> bool:
        return True  # Switching retains the running job, results and all current inputs.

    def can_close(self) -> bool:
        unsaved = [job for job in self.results if not job.saved]
        if unsaved:
            answer = QMessageBox.question(
                self, "图片尚未另存", f"还有 {len(unsaved)} 张图片未另存，退出后将丢失。逐张保存吗？",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
            if answer == QMessageBox.Cancel:
                return False
            if answer == QMessageBox.Save and not all(self.save_result(job) for job in unsaved):
                return False
        if self.pending:
            return QMessageBox.question(
                self, "原任务待确认", "退出后将无法在此查询原任务，ComfyUI 可能仍在运行。确定退出？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes
        return True

    def cancel_selected(self, channel: str | None) -> None:
        self.cancel_all()
        self.host.status.render_task()

    def update_progress(self, text: str, fraction: float) -> None:
        if self.last is not None and self.busy:
            self.host.status.update_task("image", self.last, fraction)

    def cancel_all(self) -> None:
        self.runner.cancel_current()

    def model_settings_changed(self) -> None:
        pass  # This workspace has no language model.

    def _controls(self) -> None:
        side = QVBoxLayout(self.panel)
        side.setContentsMargins(0, 0, 0, 16)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        inner = QWidget()
        inner.setObjectName("ImageControls")
        box = QVBoxLayout(inner)
        box.setContentsMargins(20, 17, 20, 12)
        box.setSpacing(9)
        side.addWidget(scroll, 1)
        scroll.setWidget(inner)
        modes = QButtonGroup(self)
        self.generate = choice("图片生成", modes, "spark")
        self.edit = choice("图片编辑", modes, "edit")
        self.generate.clicked.connect(lambda: self.set_mode(False))
        self.edit.clicked.connect(self.begin_edit)
        box.addLayout(row(self.generate, self.edit))
        self.config = action("MiniMax H3 Image  ·  16 GB", self.configure, "chevron")
        self.config.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.config.setToolTip("工作流配置")
        self.config.setAccessibleName("工作流配置")
        self.connection = label("未检查", "Secondary")
        box.addLayout(row(label("工作流配置"), self.connection, None,
                          action("打开图片", self.open_picture, "folder", quiet=True)))
        box.addWidget(self.config)
        self.image_inputs = QWidget()
        inputs = QVBoxLayout(self.image_inputs)
        inputs.setContentsMargins(0, 0, 0, 0)
        inputs.setSpacing(4)
        self.count = label("")
        inputs.addWidget(self.count)
        self.images = PictureGrid()
        inputs.addWidget(self.images)
        self.images.browse.connect(self.choose_pictures)
        self.images.dropped.connect(self.add_pictures)
        self.images.preview.connect(self.preview_input)
        self.images.insert.connect(self.insert_reference)
        self.images.remove.connect(self.remove_picture)
        box.addWidget(self.image_inputs)

        self.prompt_title = label("画面描述")
        self.description = QPlainTextEdit()
        self.description.setPlaceholderText("描述主体、环境、光线与构图…")
        self.instruction = QPlainTextEdit()
        self.instruction.setPlaceholderText("例如：将 <Picture 1> 的背景改为夜景，保持主体不变")
        self.instruction.textChanged.connect(self.dismiss_warning)
        box.addLayout(row(self.prompt_title, None,
                          action("清空", lambda: self.prompt.clear(), quiet=True)))
        for editor in (self.description, self.instruction):
            editor.setMinimumHeight(100)
            editor.setMaximumHeight(190)
            box.addWidget(editor, 1)
        self.warning = label("图片编号已变化，请核对修改要求。", "FormError")
        self.warning.setWordWrap(True)
        box.addWidget(self.warning)
        box.addWidget(label("画幅比例"))
        self.ratios = QButtonGroup(self)
        ratios = QHBoxLayout()
        ratios.setSpacing(4)
        for i, ratio in enumerate(list(RATIOS)[:5]):
            button = choice(ratio, self.ratios)
            button.setChecked(i == 0)
            ratios.addWidget(button)
        self.more = QComboBox()
        self.more.addItems(["更多", *list(RATIOS)[5:]])
        self.more.setFixedWidth(74)
        self.more.activated.connect(self.choose_more)
        self.ratios.buttonClicked.connect(lambda _: self.more.setCurrentIndex(0))
        ratios.addWidget(self.more)
        box.addLayout(ratios)
        box.addWidget(label("分辨率"))
        quality = QButtonGroup(self)
        self.draft = choice("草稿 · 4 MP", quality)
        self.high = choice("高清 · 16 MP", quality)
        self.high.setToolTip("重新生成 16 MP 图片，构图可能变化，显存需求更高")
        self.draft.setChecked(True)
        box.addLayout(row(self.draft, self.high))

        self.random = QCheckBox("每次随机")
        self.seed = QLineEdit()
        self.seed.setMaxLength(20)
        self.shuffle_seed()
        self.shuffle = action("换一个", self.shuffle_seed, "refresh")
        self.random.toggled.connect(self.seed.setDisabled)
        self.random.toggled.connect(self.shuffle.setDisabled)
        box.addLayout(row(label("随机种子"), None, self.random))
        box.addLayout(row(self.seed, self.shuffle))
        self.run_button = action("生成图片", self.start, "spark", primary=True)
        self.run_button.setObjectName("ImageRun")
        self.run_button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        bottom = row(self.run_button)
        bottom.setContentsMargins(20, 4, 20, 0)
        side.addLayout(bottom)

    def begin_edit(self) -> None:
        if not self.base and not self.refs and self.selected:
            self.base = self.selected.result
        self.set_mode(True)

    def _results(self) -> QVBoxLayout:
        layout = QVBoxLayout()
        layout.setContentsMargins(24, 14, 24, 16)
        layout.setSpacing(12)
        self.version = label("", "Secondary")
        self.compare = action("对比", self.toggle_compare)
        self.compare.setCheckable(True)
        self.compare.setProperty("imageChoice", True)
        self.compare.setMinimumWidth(72)
        self.preview = Preview()
        self.preview.zoom_requested.connect(self.zoom_result)
        self.zoom = action("放大", self.zoom_result, quiet=True)
        self.query = action("查询原任务", self.resume, "refresh")
        self.query.hide()
        self.recovery = QComboBox()
        self.recovery.setMinimumWidth(180)
        self.recovery.hide()
        self.recovery.currentIndexChanged.connect(self.update_query)
        layout.addLayout(row(label("结果预览", "PageTitle"), self.version, None, self.recovery,
                             self.query, self.compare, self.zoom))
        layout.addWidget(self.preview, 1)
        self.info = label("", "Secondary")
        self.use = action("继续修改", self.continue_edit, "edit")
        self.save = action("另存为", lambda: self.save_result(self.selected), "save")
        self.location = action("打开位置", self.open_location, "folder", quiet=True)
        layout.addLayout(row(self.info, None, self.location, self.use, self.save))
        self.history = strip(QSize(124, 74))
        self.history.currentRowChanged.connect(self.select_result)
        self.history.itemDoubleClicked.connect(lambda _: self.zoom_result())
        self.total = label("", "Secondary")
        self.delete_button = action("删除记录", self.delete_result, "close", quiet=True)
        self.delete_button.setToolTip("只删除选中的创作记录，保留另存文件和 ComfyUI 输出")
        self.parameters = action("查看参数", self.show_parameters, "doc", quiet=True)
        layout.addLayout(row(label("创作记录", "CardTitle"), self.total, None, self.delete_button, self.parameters,
                             action("运行日志", self.show_log, quiet=True)))
        layout.addWidget(self.history)
        return layout

    def configure(self) -> None:
        dialog = ConfigDialog(self, self.url, self.service)
        if dialog.exec() == QDialog.Accepted:
            url = address(dialog.url.text())
            self.settings.setValue("comfy_url", url)
            self.settings.sync()
            if self.settings.status() != QSettings.NoError:
                self.host.status.set_error("配置写入失败", "请检查设置目录权限")
                return
            self.url = url
            self.connection.setText("可用" if dialog.checked == url else "未检查")
            self.host.status.set_done("工作流配置已保存", url)

    def choose_more(self, index: int) -> None:
        if index:
            self.ratios.setExclusive(False)
            for btn in self.ratios.buttons():
                btn.setChecked(False)
            self.ratios.setExclusive(True)
        elif not self.ratios.checkedButton():
            self.ratios.buttons()[0].setChecked(True)

    def shuffle_seed(self) -> None:
        self.seed.setText(str(secrets.randbits(63)))

    @property
    def prompt(self) -> QPlainTextEdit:
        return self.instruction if self.edit.isChecked() else self.description

    def set_mode(self, editing: bool) -> None:
        (self.edit if editing else self.generate).setChecked(True)
        self.description.setVisible(not editing)
        self.instruction.setVisible(editing)
        self.image_inputs.setVisible(editing)
        self.warning.setVisible(editing and self.renumbered)
        self.prompt_title.setText("修改要求" if editing else "画面描述")
        self.run_button.setText("修改图片" if editing else "生成图片")
        self.refresh_inputs()

    def dismiss_warning(self) -> None:
        self.renumbered = False
        self.warning.hide()

    def refresh_inputs(self) -> None:
        slots = [self.base, *self.refs]
        count = len(self.refs) + int(self.base is not None)
        self.count.setText(f"底图与参考图   {count} / {MAX_IMAGES}")
        if self.base is not None and count < MAX_IMAGES:
            slots.append(None)
        self.images.populate(slots, thumbnail)

    def preview_input(self, number: int) -> None:
        picture = self.base if number == 1 else self.refs[number - 2]
        if picture is not None:
            kind = "底图" if number == 1 else "参考图"
            ImageViewer(self, pixmap(picture), kind, f"picture{number}").showFullScreen()

    def zoom_result(self) -> None:
        if self.selected and not self.preview.image.isNull():
            version = self.history.currentItem().text()
            ImageViewer(self, self.preview.image, "生成结果", version).showFullScreen()

    def insert_reference(self, number: int) -> None:
        cursor = self.instruction.textCursor()
        cursor.clearSelection()
        cursor.insertText(f"<Picture {number}>")
        self.instruction.setTextCursor(cursor)
        self.instruction.setFocus()
        self.instruction.ensureCursorVisible()

    def warn_if_referenced(self, *slots: int) -> None:
        used = {int(n) for n in PICTURE.findall(self.instruction.toPlainText()) if len(n) < 5}
        if used.intersection(slots):
            self.renumbered = True
            self.warning.show()

    def open_picture(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择图片", "", IMAGE_FILTER)
        if path:
            self.add_pictures([path], replace_base=True)

    def choose_pictures(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "添加图片", "", IMAGE_FILTER)
        self.add_pictures(files)

    def add_pictures(self, files: list[str], *, replace_base: bool = False) -> None:
        if not files or self.busy:
            return
        fill_base = self.base is None or replace_base
        if len(self.refs) + len(files) + int(not fill_base) > MAX_IMAGES:
            self.host.status.set_error("底图与参考图合计最多 10 张", "本次未添加图片")
            return
        added = []
        try:
            for path in map(Path, files):
                if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"} or not path.is_file():
                    raise ValueError(f"请选择本地 PNG、JPEG 或 WebP 图片：{path.name}")
                added.append(Picture.read(path.name, path.read_bytes()))
        except (ValueError, OSError) as exc:
            self.host.status.set_error("本次未添加图片", str(exc))
            return
        if fill_base:
            if self.base is not None:
                self.warn_if_referenced(1)
            self.base = added.pop(0)
        self.refs.extend(added)
        if fill_base:
            self.set_mode(True)
        else:
            self.refresh_inputs()

    def remove_picture(self, number: int) -> None:
        if number == 1:
            self.warn_if_referenced(1)
            self.base = None
        else:
            self.warn_if_referenced(*range(number, len(self.refs) + 2))
            self.refs.pop(number - 2)
        self.refresh_inputs()

    @property
    def selected(self) -> Job | None:
        index = self.history.currentRow()
        return self.results[index] if index >= 0 else None

    def delete_result(self) -> None:
        job = self.selected
        if job is None or self.busy:
            return
        index = self.history.currentRow()
        version = self.history.currentItem().text()
        if job.saved is None:
            answer = QMessageBox.question(
                self, "删除创作记录",
                f"{version} 尚未另存，删除后无法从创作记录恢复。\n"
                "仅移除此条记录，保留当前底图和 ComfyUI 输出。确定删除？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        # Keep row selection and the parallel result list in sync during removal.
        with QSignalBlocker(self.history):
            self.results.pop(index)
            self.history.takeItem(index)
            self.history.setCurrentRow(min(index, len(self.results) - 1))
        if self.last is job:
            self.last = None
        thumbnail.cache_clear()
        self.select_result()
        self.host.status.set_done(f"已删除记录 {version}", "另存文件和 ComfyUI 输出均保留")

    def select_result(self) -> None:
        job = self.selected
        self.compare.setChecked(False)
        self.preview.show_picture(job.result if job else None)
        self.compare.setEnabled(bool(job and job.inputs.pictures))
        self.use.setEnabled(bool(job) and not self.busy)
        self.delete_button.setEnabled(bool(job) and not self.busy)
        self.save.setEnabled(bool(job))
        self.parameters.setEnabled(bool(job))
        self.location.setVisible(bool(job and job.saved))
        self.total.setText(str(len(self.results)))
        if job and job.result:
            self.version.setText(self.history.currentItem().text())
            self.info.setText(f"{job.result.width} × {job.result.height}   ·   {job.inputs.ratio}"
                              f"   ·   {job.inputs.mp} MP   ·   种子 {job.inputs.seed}")
        else:
            self.version.clear()
            self.info.clear()
        self.zoom.setEnabled(not self.preview.image.isNull())

    def toggle_compare(self, checked: bool) -> None:
        job = self.selected
        if job and job.inputs.pictures:
            self.preview.compare(job.inputs.pictures[0] if checked else None)
            self.version.setText("左侧底图  /  右侧结果" if checked else self.history.currentItem().text())

    def continue_edit(self) -> None:
        job = self.selected
        if not job or not job.result:
            return
        self.base = job.result
        self.refs.clear()
        self.instruction.clear()
        self.set_mode(True)
        self.instruction.setFocus()
        if job.inputs.ratio in list(RATIOS)[:5]:
            self.more.setCurrentIndex(0)
            self.ratios.buttons()[list(RATIOS).index(job.inputs.ratio)].setChecked(True)
        else:
            self.more.setCurrentText(job.inputs.ratio)
            self.choose_more(self.more.currentIndex())
        (self.high if job.inputs.mp == 16 else self.draft).setChecked(True)
        self.host.status.set_done("已设置底图", "输入修改要求后生成新图，原图保留")

    def show_parameters(self) -> None:
        if self.selected:
            details(self, "图片生成参数", self.selected.details())

    def show_log(self) -> None:
        entries = list(reversed(self.log))
        if self.last and not self.busy:
            entries.append(self.last.details())
        details(self, "运行日志", "\n\n".join(entries) or "本次尚未提交任务")

    def save_result(self, job: Job | None) -> bool:
        if not job or not job.result:
            return False
        filename, _ = QFileDialog.getSaveFileName(
            self, "图片另存为", str(job.saved or Path(job.result.name).name), "PNG 图片 (*.png)")
        if not filename:
            return False
        path = Path(filename)
        if path.suffix.lower() != ".png":
            path = Path(filename + ".png")
            if path.exists() and QMessageBox.question(
                self, "覆盖图片", f"{path.name} 已存在，确认覆盖？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            ) != QMessageBox.Yes:
                return False
        try:
            job.result.save(path)
        except OSError as exc:
            QMessageBox.warning(self, "另存失败", f"{exc}\n图片仍在，可选择其他位置另存。")
            return False
        job.saved = path
        if job is self.selected:
            self.location.show()
        self.host.status.show_notice("success", "图片已保存", str(path))
        return True

    def open_location(self) -> None:
        if self.selected and self.selected.saved:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.selected.saved.parent)))

    def start(self) -> None:
        if self.busy:
            return
        if self.edit.isChecked() and not self.base:
            self.host.status.set_error("请先打开底图，或选择一张结果继续修改")
            return
        if self.renumbered and self.edit.isChecked():
            if QMessageBox.question(self, "请核对图片编号", "输入图片已变化，确认提示词仍指向正确的图片？",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            self.dismiss_warning()
        if self.random.isChecked():
            self.shuffle_seed()
        if not self.seed.text().isdecimal():
            self.host.status.set_error("种子应为非负整数")
            return
        ratio = self.more.currentText() if self.more.currentIndex() else self.ratios.checkedButton().text()
        pics = (self.base, *self.refs) if self.edit.isChecked() and self.base else ()
        inputs = Inputs(self.prompt.toPlainText(), ratio, 16 if self.high.isChecked() else 4,
                        int(self.seed.text()), pics)
        try:
            inputs.graph()
        except (ValueError, OSError) as exc:
            self.host.status.set_error("输入检查失败", str(exc))
            return
        self.submit(Job(self.url, inputs), resume=False)

    def update_query(self) -> None:
        index = self.recovery.currentIndex()
        if 0 <= index < len(self.pending):
            self.query.setText("重新取回" if self.pending[index].output else "查询原任务")

    def resume(self) -> None:
        if not self.busy and self.pending:
            self.submit(self.pending[self.recovery.currentIndex()], resume=True)

    def submit(self, job: Job, *, resume: bool) -> None:
        token = CancelToken()
        self.last = job
        status = self.host.status
        operation = "查询任务" if resume else "图片编辑" if job.inputs.pictures else "图片生成"
        status.start_task("image", job, lambda: TaskText(
            operation, location=job.phase, stopping=token.cancelled))
        self.log.append(f"{job.request_id[:8]} · {'查询原任务' if resume else '开始创作'}")
        service = self.service

        def execute(report: Callable[[str], None]) -> Picture:
            return asyncio.run(service.run(job, token, report, resume=resume))

        def success(picture: Picture) -> None:
            self.results.insert(0, job)
            self.result_number += 1
            title = f"V{self.result_number:02}"
            self.history.insertItem(0, picture_item(picture, title))
            self.history.setCurrentRow(0)
            self.history.scrollToItem(self.history.item(0))
            self.select_result()
            self.log.append(f"{job.request_id[:8]} · {title} 完成 · {picture.width} × {picture.height}")
            status.finish_task("image", job, ("success", "图片生成完成", "请选择另存为或继续修改"))
            if job.url == self.url:
                self.connection.setText("可用")

        def failed(exc: BaseException | None = None) -> None:
            if exc:
                job.error = explain(exc)
            elif job.recoverable:
                job.error = "已停止本地等待，ComfyUI 可能仍在运行"
            else:
                job.error = "已停止，尚未提交"
            hint = "可重新取回" if job.output else "可查询原任务" if job.recoverable else ""
            self.log.append(f"{job.request_id[:8]} · {job.phase} · {job.error}")
            title = job.phase + ("失败" if exc else "已停止")
            if job.recoverable and not job.output:
                title = "远端任务待确认"
            status.finish_task("image", job, ("error" if exc else "warning", title,
                                               job.error + ("，" + hint if hint else "")))
            if job.phase == "检查工作流" and exc and job.url == self.url:
                self.connection.setText("检查失败")

        def done() -> None:
            status.clear_tasks()
            if job in self.pending:
                self.pending.remove(job)
            if job.recoverable:
                self.pending.append(job)
            self.recovery.clear()
            for original in self.pending:
                self.recovery.addItem(f"{original.request_id[:8]} · {original.phase}")
            self.recovery.setCurrentIndex(len(self.pending)-1)
            self.recovery.setVisible(len(self.pending) > 1)
            self.query.setVisible(bool(self.pending))
            self.use.setEnabled(bool(self.selected))
            self.delete_button.setEnabled(bool(self.selected))

        self.runner.run(execute, cancel_token=token, pass_progress=True,
                        disable=[self.panel, self.use, self.delete_button, self.recovery, self.query],
                        on_success=success, on_error=failed, on_cancelled=failed, on_done=done)
