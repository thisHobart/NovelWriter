"""手动选择阶段和章节，显式生成、讨论、保存。"""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QLabel,
    QMessageBox,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.common import api_providers as api
from core.common.cancellation import CancelToken
from core.generation import text_model
from core.generation.novel import MATERIALS, STAGES, Message, Novel
from core.generation.novel_store import FILENAME, ProjectFile
from core.generation.writing import (
    DISCUSSION,
    build_messages,
    discussion_messages,
    generated_chapter_text,
    target_key,
)
from core.gui.feature import FeatureHost
from core.gui.model_config_dialog import ModelConfigDialog
from core.gui.pages.novel.content_page import ContentPage, PromptDialog
from core.gui.pages.novel.parameters_page import ParametersPage
from core.gui.pages.novel.revision_panel import RevisionPanel
from core.gui.pages.novel.step_rail import StepRail
from core.gui.task_runner import TaskRunner
from core.gui.widgets import PageHeader, primary_button, secondary_button

SUBTITLES = {
    "parameters": "填写创作想法，按需调整默认参数",
    "world": "依据作品参数",
    "characters": "依据作品参数、世界设定",
    "structure": "依据作品参数、世界设定和人物设计",
    "scenes": "依据已有设定、人物和故事结构",
    "chapters": "依据上游材料、场景规划和前文",
}


class NovelWorkspace(QWidget):
    def __init__(self, host: FeatureHost, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.host = host
        self.status = host.status
        self.runner = TaskRunner()
        self.rail = StepRail()
        self.side_panel = self.rail
        self.project: ProjectFile | None = None
        self.stage = "parameters"
        self._loading = False
        self.parameters_page = ParametersPage()
        self.pages = {key: ContentPage(key, STAGES[key]) for key in (*MATERIALS, "chapters")}
        self.chapter_page = self.pages["chapters"]
        self.stack = QStackedWidget()
        self.stack.addWidget(self.parameters_page)
        for page in self.pages.values():
            self.stack.addWidget(page)
        self.revision_panel = RevisionPanel()
        self._layout()
        self._wire()
        self._load(None, Novel())

    def _layout(self) -> None:
        self.preview_button = secondary_button("查看提示词")
        self.save_button = secondary_button("保存作品", "save")
        self.save_button.setShortcut(QKeySequence.Save)
        self.generate_button = primary_button("生成", "spark")
        self.header = PageHeader("", actions=[self.preview_button, self.save_button, self.generate_button])
        self.problem = QLabel()
        self.problem.setTextFormat(Qt.PlainText)
        self.problem.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.problem.setObjectName("FormError")
        self.problem.setWordWrap(True)
        self.problem.setContentsMargins(24, 10, 24, 0)
        self.problem.hide()
        center = QWidget()
        middle = QVBoxLayout(center)
        middle.setContentsMargins(0, 0, 0, 0)
        middle.setSpacing(0)
        middle.addWidget(self.header)
        middle.addWidget(self.problem)
        middle.addWidget(self.stack, 1)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(center)
        splitter.addWidget(self.revision_panel)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([850, 340])
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(splitter)

    def _wire(self) -> None:
        self.rail.new_button.clicked.connect(self._new)
        self.rail.open_button.clicked.connect(self._open)
        self.rail.step_selected.connect(self._navigate)
        self.rail.model_combo.currentIndexChanged.connect(self._model_changed)
        self.rail.config_button.clicked.connect(self._configure_model)
        self.preview_button.clicked.connect(self._preview)
        self.generate_button.clicked.connect(self._generate)
        self.save_button.clicked.connect(self.save)
        self.parameters_page.changed.connect(self._parameters_changed)
        for key, page in self.pages.items():
            page.editor.textChanged.connect(lambda stage=key: self._text_changed(stage))
        self.chapter_page.chapter.valueChanged.connect(self._show_chapter)
        self.revision_panel.changed.connect(self._changed)
        self.revision_panel.quote_requested.connect(self._quote)
        self.revision_panel.send_requested.connect(self._discuss)
        self.revision_panel.preview_requested.connect(self._preview_discussion)
        self.runner.task_started.connect(lambda _: self._set_busy(True))
        self.runner.task_finished.connect(lambda: self._set_busy(False))

    # 作品数据与编辑缓冲。更换章节或页面不读写文件。
    def _load(self, project: ProjectFile | None, book: Novel) -> None:
        self._loading = True
        try:
            self.project = project
            self.book = book
            self.saved = deepcopy(book)
            self.parameters_page.set_values(book.parameters)
            self.rail.set_work_title(book.parameters["novel_title"])
            self._restore_model(book.provider)
            for stage in MATERIALS:
                self.pages[stage].set_content(book.texts[stage])
            with QSignalBlocker(self.chapter_page.chapter):
                self.chapter_page.chapter.setValue(1)
            self._show_chapter(1)
            self.revision_panel.set_sessions(book.conversations)
        finally:
            self._loading = False
        self._navigate("parameters")
        self._idle()

    @property
    def dirty(self) -> bool:
        return self.book != self.saved

    def _parameters_changed(self) -> None:
        if not self._loading:
            self.book.parameters = self.parameters_page.values()
            self.rail.set_work_title(self.book.parameters["novel_title"])
            self._changed()

    def _text_changed(self, stage: str) -> None:
        if self._loading:
            return
        text = self.pages[stage].editor.toPlainText()
        if stage == "chapters":
            number = self.chapter_page.chapter.value()
            if text:
                self.book.chapters[number] = text
            else:
                self.book.chapters.pop(number, None)
        else:
            self.book.texts[stage] = text
        self._changed()

    def _changed(self) -> None:
        if not self._loading and not self.busy:
            self.problem.hide()
            self._buttons()
            self._idle()

    def _show_chapter(self, number: int) -> None:
        with QSignalBlocker(self.chapter_page.editor):
            self.chapter_page.editor.setPlainText(self.book.chapters.get(number, ""))
        if not self._loading:
            self.problem.hide()
            self._buttons()

    def _navigate(self, key: str) -> None:
        if key not in STAGES:
            return
        self.stage = key
        self.rail.rows[key].setChecked(True)
        self.stack.setCurrentWidget(self.pages.get(key, self.parameters_page))
        self.header.set_title(STAGES[key])
        self.header.set_subtitle(SUBTITLES[key])
        self.problem.hide()
        self._buttons()

    def _buttons(self) -> None:
        writing = self.stage != "parameters"
        self.generate_button.setVisible(writing)
        self.preview_button.setVisible(writing)
        self.save_button.setEnabled(not self.busy)
        if writing:
            has_text = not self.pages[self.stage].editor.document().isEmpty()
            self.generate_button.setEnabled(not self.busy and not has_text)
            self.generate_button.setToolTip("已有内容，请直接编辑和保存" if has_text else "仅生成当前内容")

    def _new(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "新建作品 · 选择或创建一个空目录")
        if directory:
            self.new_project(directory)

    def _open(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "打开作品 · 选择作品所在的目录")
        if directory:
            self.open_project(directory)

    def new_project(self, directory: str | Path) -> bool:
        if self.busy or not self._confirm_leave():
            return False
        try:
            project = ProjectFile.new(directory)
            book = Novel(provider=self.selected_model())
            project.save(book)
        except (OSError, ValueError) as exc:
            self._error("新建失败", str(exc))
            return False
        self._load(project, book)
        return True

    def open_project(self, directory: str | Path) -> bool:
        if self.busy or not self._confirm_leave():
            return False
        try:
            project, book = ProjectFile.open(directory)
        except (OSError, ValueError) as exc:
            self._error("打开失败", str(exc))
            return False
        self._load(project, book)
        return True

    def save(self) -> bool:
        if self.busy:
            return False
        try:
            project = self.project
            if project is None:
                directory = QFileDialog.getExistingDirectory(self, "保存作品 · 选择或创建一个空目录")
                if not directory:
                    return False
                project = ProjectFile.new(directory)
            project.save(self.book)
        except (OSError, ValueError) as exc:
            self._error("保存失败", str(exc))
            return False
        self.project = project
        affected = self.book.affected_by_edits(self.saved)
        self.saved = deepcopy(self.book)
        self.problem.hide()
        location = self._location()
        if affected:
            location = "可能受影响：" + "、".join(affected) + "（保留原文）  ·  " + location
        self.status.set_done("作品已保存", location)
        self.status.set_right(self.book.usage_label())
        return True

    def _confirm_leave(self) -> bool:
        if not self.dirty:
            return True
        result = QMessageBox.question(
            self, "作品尚未保存", "是否保存当前作品的输入、稿件和讨论？",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save,
        )
        return result == QMessageBox.Discard or (result == QMessageBox.Save and self.save())

    # 模型选择由作品记住，连接信息仍由主窗的公共配置窗口管理。
    def selected_model(self) -> str:
        return self.rail.model_combo.currentData()

    def _restore_model(self, provider: str) -> None:
        with QSignalBlocker(self.rail.model_combo):
            self.rail.model_combo.setCurrentIndex(self.rail.model_combo.findData(provider))
        self.rail.refresh_model()

    def _model_changed(self) -> None:
        self.book.provider = self.selected_model()
        self.rail.refresh_model()
        self._changed()

    def _configure_model(self) -> None:
        if self.busy:
            return
        dialog = ModelConfigDialog(self.selected_model(), self, disable_transitions=True)
        try:
            if dialog.exec() == QDialog.Accepted:
                index = self.rail.model_combo.findData(dialog.selected_provider())
                self.rail.model_combo.setCurrentIndex(index)
                self.host.model_settings_saved()
                self.status.set_done("模型配置已保存", self._location())
                self.status.set_right(self.book.usage_label())
        finally:
            dialog.deleteLater()

    def model_settings_changed(self) -> None:
        self.rail.refresh_model()

    # 请求内容。导航只选页面，只有准备发送时才检查作者保存的材料。
    def _writing_messages(self) -> tuple[Message, ...]:
        if self.project is None:
            raise ValueError("请先保存作品，再使用已保存的材料生成")
        if self.saved.parameters != self.book.parameters:
            raise ValueError("作品参数已修改，请先保存作品")
        for key in MATERIALS:
            if key == self.stage:
                break
            if self.book.texts[key] != self.saved.texts[key]:
                raise ValueError(f"{STAGES[key]}已修改，请先保存作品")
        number = self.chapter_page.chapter.value()
        if self.stage == "chapters":
            for n in self.saved.chapters.keys() | self.book.chapters.keys():
                if n < number and self.book.chapters.get(n) != self.saved.chapters.get(n):
                    raise ValueError(f"第 {n} 章已修改，请先保存作品")
        return build_messages(self.saved, self.stage, number)

    def _prompt_dialog(self, title: str, messages: tuple[Message, ...], key: str = "") -> None:
        recorded = self.book.requests.get(key)
        if recorded:
            model = recorded.model
            if recorded.returned_model and recorded.returned_model != model:
                model += f"（返回 {recorded.returned_model}）"
            detail = f"已发送 · {api.PROVIDER_LABELS.get(recorded.provider, recorded.provider)} · {model}"
            detail += "  ·  " + recorded.usage_label()
        else:
            detail = "待发送 · " + self.rail.model_combo.currentText()
            try:
                detail += " · " + api.get_config(self.selected_model()).model
            except (OSError, ValueError):
                detail += " · 配置不完整"
        dialog = PromptDialog(title, detail, messages, self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _preview(self) -> None:
        if self.stage not in self.pages:
            return
        key = target_key(self.stage, self.chapter_page.chapter.value())
        title = STAGES[self.stage] + " · 提示词"
        if key in self.book.requests and not self.pages[self.stage].editor.document().isEmpty():
            self._prompt_dialog(title, self.book.requests[key].messages, key)
            return
        try:
            self._prompt_dialog(title, self._writing_messages())
        except ValueError as exc:
            self._error("无法预览", str(exc))

    def _generate(self) -> None:
        if self.busy or self.stage not in self.pages:
            return
        page = self.pages[self.stage]
        if not page.editor.document().isEmpty():
            return
        try:
            messages = self._writing_messages()
        except ValueError as exc:
            self._error("无法生成", str(exc))
            return
        number = self.chapter_page.chapter.value()
        key = target_key(self.stage, number)
        label = f"第 {number} 章" if self.stage == "chapters" else STAGES[self.stage]

        def show_result(text: str) -> None:
            if page is self.chapter_page:
                text = generated_chapter_text(text)
            page.set_content(text)

        self._request(key, label, messages, show_result)

    def _quote(self) -> None:
        origin = STAGES[self.stage]
        if self.stage == "chapters":
            origin += f" · 第 {self.chapter_page.chapter.value()} 章"
        text = self.stack.currentWidget().selection()
        if not text.strip():
            self._error("未选中文字", "请先在当前页面选中想讨论的文字")
            return
        self.revision_panel.attach(origin + "\n" + text)

    def _preview_discussion(self) -> None:
        session = self.revision_panel.session
        if session.draft.strip():
            self._prompt_dialog("讨论 · 提示词", discussion_messages(session))
        elif session.messages:
            last = self.book.requests.get("chat")
            messages = (Message("system", DISCUSSION), *session.messages[:-1])
            if last and last.messages == messages:
                self._prompt_dialog("讨论 · 提示词", last.messages, "chat")
            else:
                self._error("无法预览", "请输入新的讨论问题后查看待发提示词")

    def _discuss(self) -> None:
        if self.busy:
            return
        try:
            messages = discussion_messages(self.revision_panel.session)
        except ValueError as exc:
            self._error("无法发送", str(exc))
            return
        self._request("chat", "讨论", messages,
                      lambda text: self.revision_panel.accept_reply(messages[-1], text))

    def _request(self, key: str, label: str, messages: tuple[Message, ...],
                 accept: Callable[[str], None]) -> None:
        try:
            config = api.get_config(self.selected_model())
        except (OSError, ValueError) as exc:
            self._error("模型配置不可用", str(exc))
            return
        token = CancelToken()
        self.problem.hide()
        action = "AI 正在回复" if key == "chat" else f"正在生成{label}"
        self.status.set_busy(action, self._location())
        self.status.set_right(self.book.usage_label())

        def cancelled() -> None:
            self._error("已停止等待", "远端可能仍在处理，当前内容未改动", finished=True)

        def success(reply: text_model.Reply) -> None:
            if token.cancelled:
                cancelled()
                return
            self.book.record(key, reply.request)
            if reply.text.strip():
                accept(reply.text)
            if reply.notice:
                self._error("请检查模型回复", f"{label} · {reply.notice}", finished=True)
            else:
                text = "讨论已回复" if key == "chat" else f"{label}已生成"
                self.status.set_done(text + " · 未保存", self._location())
                self.status.set_right(self.book.usage_label())

        self.runner.run(
            lambda: text_model.complete(config, messages, token),
            cancel_token=token,
            on_success=success,
            on_error=lambda exc: self._error("请求失败", str(exc) or type(exc).__name__, finished=True),
            on_cancelled=cancelled,
        )

    def _set_busy(self, busy: bool) -> None:
        for widget in (self.rail.new_button, self.rail.open_button, self.rail.model_combo,
                       self.rail.config_button, self.chapter_page.chapter, self.parameters_page):
            widget.setEnabled(not busy)
        for page in self.pages.values():
            page.editor.setReadOnly(busy)
        self.revision_panel.set_busy(busy)
        self._buttons()

    def _location(self) -> str:
        return f"输出目录 {self.project.root}" if self.project else "尚未选择作品目录"

    def _idle(self) -> None:
        if self.dirty:
            self.status.set_dirty("作品未保存", self._location())
        elif self.project and self.project.legacy:
            self.status.set_idle(f"旧作品 · 保存将新建 {FILENAME}  ·  {self._location()}")
        else:
            self.status.set_idle(self._location())
        self.status.set_right(self.book.usage_label())

    def _error(self, title: str, reason: str, *, finished: bool = False) -> None:
        self.problem.setText(reason)
        self.problem.show()
        if finished or not self.busy:
            self.status.set_error(title, self._location())
            self.status.set_right(self.book.usage_label())

    # Feature 生命周期
    @property
    def busy(self) -> bool:
        return self.runner.busy

    def enter(self) -> None:
        self.rail.refresh_model()
        self._idle()

    def can_leave(self) -> bool:
        if self.busy or not self._confirm_leave():
            return False
        if self.dirty:
            self._load(self.project, deepcopy(self.saved))
        return True

    def can_close(self) -> bool:
        if self.busy and self.dirty:
            self._error("任务运行中", "请先停止当前任务，再处理未保存的作品")
            return False
        return self._confirm_leave()

    def cancel_selected(self, _channel: str | None) -> None:
        self.runner.cancel_current()

    def cancel_all(self) -> None:
        self.runner.cancel_current()
