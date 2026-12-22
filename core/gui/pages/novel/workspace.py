"""手动选择阶段和章节，显式生成、讨论、保存。"""
from __future__ import annotations

import inspect
import json
import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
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
from core.common.cancellation import CancelToken, GenerationCancelled
from core.generation import direct_context, discussion, text_model
from core.generation.discussion_context import (
    DEFAULT_DISCUSSION_CONTEXT_TOKENS,
    DiscussionContext,
    DiscussionSnapshot,
    build_context,
)
from core.generation.discussion_tools import tool_specs
from core.generation.novel import (
    MATERIALS,
    STAGES,
    Conversation,
    DiscussionSource,
    DiscussionTurn,
    Message,
    Novel,
)
from core.generation.novel_store import FILENAME, ProjectFile
from core.generation.streaming import StreamEvent
from core.generation.writing import (
    CHAPTER_HEADING,
    build_idea_messages,
    build_messages,
    generated_chapter_text,
    target_key,
)
from core.gui.feature import FeatureHost
from core.gui.model_config_dialog import ModelConfigDialog
from core.gui.pages.novel.content_page import ContentPage, PromptDialog, ProseStyleDialog
from core.gui.pages.novel.discussion_meter import DiscussionMeter
from core.gui.pages.novel.parameters_page import ParametersPage
from core.gui.pages.novel.revision_panel import RevisionPanel
from core.gui.pages.novel.step_rail import StepRail
from core.gui.pages.novel.stream import StreamRelay, activity_label, phase_label
from core.gui.task_runner import TaskRunner
from core.gui.widgets import PageHeader, primary_button, secondary_button
from core.gui.widgets.status_bar import TaskText

SUBTITLES = {
    "parameters": "整理故事构想，按需调整标题与篇幅",
    "world": "依据作品参数",
    "characters": "依据作品参数、世界设定",
    "structure": "依据作品参数、世界设定和人物设计",
    "scenes": "依据已有设定、人物和故事结构",
    "chapters": "依据上游材料、场景规划和前文",
}


def _supported_keywords(function: Callable, values: dict[str, object]) -> dict[str, object]:
    """兼容仍使用旧签名的集成调用方和测试替身。"""
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return values
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD
           for parameter in signature.parameters.values()):
        return values
    return {name: value for name, value in values.items() if name in signature.parameters}


@dataclass(frozen=True)
class _PendingAccess:
    config: api.APIConfig
    session: Conversation
    context: DiscussionContext
    turn: DiscussionTurn
    first: discussion.DiscussionResult


class NovelWorkspace(QWidget):
    _lookup_finished = Signal(object, str)

    def __init__(self, host: FeatureHost, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.host = host
        self.status = host.status
        self.status.use_compact_tasks()
        self.runner = TaskRunner()
        self.chat_runner = TaskRunner()
        self._writing_state = ""
        self._writing_token: CancelToken | None = None
        self._chat_token: CancelToken | None = None
        self._pending_access: _PendingAccess | None = None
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
        self.discussion_meter = DiscussionMeter()
        self.status.add_right_widget(self.discussion_meter)
        self._capacity_timer = QTimer(self)
        self._capacity_timer.setSingleShot(True)
        self._capacity_timer.setInterval(150)
        self._capacity_timer.timeout.connect(self._refresh_capacity)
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
        for stage in MATERIALS:
            self.pages[stage].material_changed.connect(self._material_changed)
        self.chapter_page.editor.textChanged.connect(self._chapter_changed)
        self.chapter_page.chapter.valueChanged.connect(self._show_chapter)
        self.chapter_page.chapter.create_requested.connect(self._create_chapter)
        self.chapter_page.chapter.style_requested.connect(self._edit_prose_style)
        self.revision_panel.changed.connect(self._changed)
        self.revision_panel.history.currentIndexChanged.connect(self._schedule_capacity)
        self.revision_panel.allow_tools.toggled.connect(self._schedule_capacity)
        self.revision_panel.quote_requested.connect(self._quote)
        self.revision_panel.send_requested.connect(self._discuss)
        self.revision_panel.access_decided.connect(self._decide_access)
        self.revision_panel.preview_requested.connect(self._preview_discussion)
        self.runner.progress.connect(self._writing_progress)
        self.chat_runner.progress.connect(self._discussion_progress)
        self._lookup_finished.connect(self._show_lookup, Qt.QueuedConnection)
        for runner in (self.runner, self.chat_runner):
            runner.task_started.connect(self._sync_controls)
            runner.task_finished.connect(self._sync_controls)

    # 作品数据与编辑缓冲。更换章节或页面不读写文件。
    def _load(self, project: ProjectFile | None, book: Novel) -> None:
        self._loading = True
        try:
            self.project = project
            self.book = book
            self.saved = deepcopy(book)
            self.parameters_page.set_values(book.parameters)
            self.chapter_page.chapter.set_style_enabled(book.prose_style_enabled)
            self.rail.set_work_title(book.parameters["novel_title"])
            self._restore_model(book.provider)
            for stage in MATERIALS:
                self.pages[stage].load_material(book.texts[stage])
                self.pages[stage].set_incomplete("")
            with QSignalBlocker(self.chapter_page.chapter):
                self.chapter_page.chapter.setValue(1)
            self._show_chapter(1)
            self.chapter_page.set_incomplete("")
            self._refresh_chapter_catalog()
            if self._pending_access:
                discussion.resolve_without_tools(self._pending_access.first, cancel=True)
                self._pending_access = None
            self.revision_panel.set_sessions(book.conversations)
            self.revision_panel.allow_tools.setChecked(False)
            self._last_result: tuple[str, str, bool] | None = None
            self.status.set_summary("")
        finally:
            self._loading = False
        self._navigate("parameters")
        self._sync_controls()
        self._idle()
        self.discussion_meter.set_usage(book.total_tokens, book.missing_usage)
        self._capacity_timer.stop()
        self._refresh_capacity()

    @property
    def dirty(self) -> bool:
        return self.book != self.saved

    def _parameters_changed(self) -> None:
        if not self._loading:
            self.book.parameters = self.parameters_page.values()
            self.rail.set_work_title(self.book.parameters["novel_title"])
            self._changed()

    def _edit_prose_style(self) -> None:
        dialog = ProseStyleDialog(self.book.prose_style, self.book.prose_style_enabled, self)
        dialog.quote_requested.connect(self._quote_style)
        try:
            if dialog.exec() == QDialog.Accepted:
                self._set_prose_style(dialog.style_edit.toPlainText(), dialog.enabled.isChecked())
        finally:
            dialog.deleteLater()

    def _set_prose_style(self, style: str, enabled: bool) -> None:
        self.book.prose_style = style
        self.book.prose_style_enabled = enabled
        self.chapter_page.chapter.set_style_enabled(enabled)
        pending = self._pending_access
        if not enabled and pending and pending.context.snapshot.prose_style is not None:
            request = pending.first.access_request
            if request.needs_style:
                self._decide_access(request, "declined")
            else:
                self._pending_access = replace(pending, context=request.revoke_style())
        self._changed()

    def _quote_style(self, text: str) -> None:
        if text.strip():
            source = DiscussionSource("prose_style", unsaved=self.book.active_prose_style != self.saved.active_prose_style)
            self.revision_panel.attach("正文文笔风格\n" + text, source)

    def _create_chapter(self, number: int) -> None:
        self.book.chapters.setdefault(number, "")
        self.chapter_page.chapter.setValue(number)
        self.chapter_page.editor.setFocus()
        self._changed()

    def _chapter_changed(self) -> None:
        number = self.chapter_page.chapter.value()
        text = self.chapter_page.editor.toPlainText()
        if text:
            self.book.chapters[number] = text
        else:
            self.book.chapters.pop(number, None)
        self._refresh_chapter_catalog()
        self._changed()

    def _set_material(self, stage: str, text: str) -> None:
        self.pages[stage].load_material(text)
        self._material_changed(stage, text)

    def _material_changed(self, stage: str, text: str) -> None:
        self.book.texts[stage] = text
        if stage == "scenes":
            self._refresh_chapter_catalog()
        self._changed()

    @staticmethod
    def _chapter_titles(text: str) -> dict[int, str]:
        titles: dict[int, str] = {}
        for match in CHAPTER_HEADING.finditer(text):
            number = int(match[1])
            line_end = text.find("\n", match.start())
            line = text[match.start(): line_end if line_end >= 0 else len(text)]
            rest = line[match.end() - match.start():]
            rest = rest.strip().strip("【】*# ").lstrip("：:、.·|- ").strip()
            if rest and number not in titles:
                titles[number] = rest
        return titles

    def _refresh_chapter_catalog(self) -> None:
        planned = self._chapter_titles(self.book.texts.get("scenes", ""))
        # 第一章始终可选，无需向作品写入额外的空章。
        numbers = set(planned) | set(self.book.chapters) | {1, self.chapter_page.chapter.value()}
        entries = []
        for number in sorted(numbers):
            body = self.book.chapters.get(number, "")
            title = planned.get(number, "")
            if not title:
                title = self._chapter_titles(body).get(number, "")
            if not title:
                heading = re.match(r"\s*(?:#+\s*)?第[零〇一二三四五六七八九十百千万两]+章[ \t：:、·-]+([^\r\n]+)", body)
                if heading:
                    title = heading[1].strip()
            entries.append((number, title, bool(body.strip())))
        self.chapter_page.chapter.set_catalog(entries)

    def _has_content(self) -> bool:
        if self.stage == "parameters":
            return self.parameters_page.generated_idea_unchanged
        if self.stage in MATERIALS:
            return bool(self.book.texts[self.stage])
        return not self.chapter_page.editor.document().isEmpty()

    def _changed(self) -> None:
        if self._loading:
            return
        self._buttons()
        if not self.busy:
            self.problem.hide()
            self._idle()

    def _show_chapter(self, number: int) -> None:
        with QSignalBlocker(self.chapter_page.editor):
            self.chapter_page.editor.setPlainText(self.book.chapters.get(number, ""))
        if not self._loading:
            self._refresh_chapter_catalog()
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
        self.revision_panel.set_target(self._discussion_target().label)
        self._schedule_capacity()
        self.generate_button.setVisible(True)
        self.preview_button.setVisible(True)
        has_text = self._has_content()
        has_idea = bool(self.book.parameters.get("idea", "").strip())
        can_generate = has_idea if self.stage == "parameters" else not has_text
        if self.stage == "parameters":
            can_generate = has_idea and not has_text
            self.preview_button.setEnabled(has_idea or "parameters" in self.book.requests)
        self.generate_button.setEnabled(not self.runner.busy and can_generate)
        self.generate_button.setToolTip("已有内容，可查看和保存" if has_text else "仅生成当前内容")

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
        original_conversations = self.book.conversations
        saved_conversations = list(self.revision_panel.sessions)
        if self.revision_panel._pending is not None:
            current = self.revision_panel.session_for_save()
            index = saved_conversations.index(self.revision_panel.session)
            saved_conversations[index] = current
            self.book.conversations = saved_conversations
        try:
            project = self.project
            if project is None:
                directory = QFileDialog.getExistingDirectory(self, "保存作品 · 选择或创建一个空目录")
                if not directory:
                    return False
                project = ProjectFile.new(directory)
            project.save(self.book)
        except (OSError, ValueError) as exc:
            self.book.conversations = original_conversations
            self._error("保存失败", str(exc))
            return False
        self.project = project
        affected = self.book.affected_by_edits(self.saved)
        self.saved = deepcopy(self.book)
        self.problem.hide()
        impact = "可能受影响：" + "、".join(affected) + "（保留原文）" if affected else ""
        self._system_result("作品已保存", impact)
        self._schedule_capacity()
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
        if self.busy or self._pending_access:
            return
        dialog = ModelConfigDialog(self.selected_model(), self, disable_transitions=True)
        try:
            if dialog.exec() == QDialog.Accepted:
                index = self.rail.model_combo.findData(dialog.selected_provider())
                self.rail.model_combo.setCurrentIndex(index)
                self.host.model_settings_saved()
                self._system_result("模型配置已保存")
        finally:
            dialog.deleteLater()

    def model_settings_changed(self) -> None:
        self.rail.refresh_model()

    # 请求内容。导航只选页面，只有准备发送时才检查作者保存的材料。
    def _writing_messages(self) -> tuple[Message, ...]:
        if self.stage == "parameters":
            return build_idea_messages(self.book.parameters)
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
            if self.saved.active_prose_style != self.book.active_prose_style:
                raise ValueError("正文文笔风格已修改，请先保存作品")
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
        key = target_key(self.stage, self.chapter_page.chapter.value())
        title = STAGES[self.stage] + " · 提示词"
        if key in self.book.requests and self._has_content():
            self._prompt_dialog(title, self.book.requests[key].messages, key)
            return
        try:
            self._prompt_dialog(title, self._writing_messages())
        except ValueError as exc:
            self._error("无法预览", str(exc))

    def _generate(self) -> None:
        if self.runner.busy or self.stage not in (*MATERIALS, "chapters", "parameters"):
            return
        page = self.parameters_page if self.stage == "parameters" else self.pages[self.stage]
        if self._has_content():
            return
        number = self.chapter_page.chapter.value()
        label = f"第 {number} 章" if self.stage == "chapters" else STAGES[self.stage]
        try:
            messages = self._writing_messages()
        except ValueError as exc:
            self._error(f"{label} · 未发送请求", str(exc))
            return
        key = target_key(self.stage, number)

        stage = self.stage

        def show_result(text: str) -> bool:
            if stage == "chapters":
                body = generated_chapter_text(text)
                if not body.strip():
                    return False
                page.editor.setPlainText(body)
            elif stage == "parameters":
                page.apply_generated_idea(text)
                self.book.parameters["idea"] = text
                self._changed()
            else:
                self._set_material(stage, text)
            return True

        self._request(key, label, messages, show_result, page, agentic=stage != "parameters")

    def _quote(self) -> None:
        page = self.stack.currentWidget()
        text = page.selection()
        if not text.strip():
            self._error("未选中文字", "请先在当前页面选中想讨论的文字")
            return
        source = self._discussion_target()
        cursor = None
        if self.stage == "chapters" or (self.stage in MATERIALS and page.edit_button.isChecked()):
            cursor = (page.editor if self.stage == "chapters" else page.source).textCursor()
        if cursor is not None:
            document = cursor.document()
            first = document.findBlock(cursor.selectionStart()).blockNumber() + 1
            last = document.findBlock(cursor.selectionEnd() - 1).blockNumber() + 1
            source = DiscussionSource(source.stage, source.chapter, first, last, source.unsaved)
        self.revision_panel.attach(source.label + "\n" + text, source)

    def _discussion_target(self) -> DiscussionSource:
        if self.stage == "chapters":
            number = self.chapter_page.chapter.value()
            changed = self.book.chapters.get(number, "") != self.saved.chapters.get(number, "")
            return DiscussionSource(self.stage, number, unsaved=changed)
        if self.stage == "parameters":
            changed = self.book.parameters != self.saved.parameters
        else:
            changed = self.book.texts[self.stage] != self.saved.texts[self.stage]
        return DiscussionSource(self.stage, unsaved=changed)

    def _discussion_context(self, *, preview: bool = False) -> DiscussionContext:
        target = self._discussion_target()
        snapshot = DiscussionSnapshot.copy(self.book, self.saved, target.stage, target.chapter)
        panel = self.revision_panel
        return build_context(snapshot, panel.session, allow_tools=panel.allow_tools.isChecked(), preview=preview)

    def _schedule_capacity(self) -> None:
        if not self._loading:
            self._capacity_timer.start()

    def _refresh_capacity(self) -> None:
        access = self._pending_access
        context = (discussion.context_with_permission(access.context) if access
                   else self._discussion_context(preview=True))
        payload = {"messages": [asdict(message) for message in context.messages],
                   **api.request_options(access.config.provider if access else self.selected_model())}
        if context.allow_tools:
            payload["tools"] = tool_specs(context.snapshot)
        estimate = text_model.estimate_tokens(json.dumps(payload, ensure_ascii=False))
        self.discussion_meter.set_capacity(estimate, awaiting_access=access is not None)

    def _preview_discussion(self) -> None:
        context = self._discussion_context(preview=True)
        detail = "待发送" if context.question.strip() else "当前上下文"
        detail += " · " + self.rail.model_combo.currentText()
        try:
            detail += " · " + api.get_config(self.selected_model()).model
        except (OSError, ValueError):
            detail += " · 配置不完整"
        tokens = DEFAULT_DISCUSSION_CONTEXT_TOKENS
        detail += f" · 默认上下文 {tokens // 1000}K（{tokens:,} Token）"
        self._show_discussion_prompt("讨论 · 提示词", detail, discussion.preview_text(context))

    def _show_discussion_prompt(self, title: str, detail: str, text: str) -> None:
        dialog = PromptDialog(title, detail, (), self, text=text)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _discussion_progress(self, text: str, _fraction: float) -> None:
        if self._chat_token is not None and not self._chat_token.cancelled:
            self.revision_panel.set_progress(text)

    def _show_lookup(self, token: CancelToken, outcome: str) -> None:
        if token is self._chat_token and not token.cancelled:
            self.revision_panel.lookup_finished(outcome)

    def _discuss(self) -> None:
        if self.chat_runner.busy or self._pending_access is not None:
            return
        panel = self.revision_panel
        try:
            context = self._discussion_context()
            config = api.get_config(self.selected_model())
        except (OSError, ValueError) as exc:
            panel.issue.setText(f"未发送请求 · {exc}")
            panel.issue.show()
            return
        turn = DiscussionTurn(len(panel.session.messages), context.snapshot.stage, context.snapshot.chapter,
                              context.quote, (), context.quote_source)
        panel.begin_pending(context.question, turn)
        self._start_discussion(config, context, turn)

    def _decide_access(self, request: object, decision: str) -> None:
        pending = self._pending_access
        panel = self.revision_panel
        if (self.chat_runner.busy or pending is None or pending.session is not panel.session
                or pending.first.access_request is not request or panel.access_request is not request
                or decision not in ("allowed", "declined", "cancelled")):
            return
        # 先消费申请，重复点击、旧项目的按钮或回调均不能再次触发请求。
        self._pending_access = None
        if decision == "allowed":
            panel.clear_access()
            panel.set_progress("已允许本轮查阅，正在核对材料…")
            self._start_discussion(pending.config, pending.context, pending.turn, pending.first)
            return
        result = discussion.resolve_without_tools(pending.first, cancel=decision == "cancelled")
        self._receive_discussion(result, pending.turn, counted_rounds=1)
        self._sync_controls()

    def _start_discussion(self, config: api.APIConfig, context: DiscussionContext, turn: DiscussionTurn,
                          first: discussion.DiscussionResult | None = None) -> None:
        panel = self.revision_panel
        token = self._chat_token = CancelToken()

        phase = {"text": "正在思考中…"}

        def update(event: StreamEvent) -> None:
            label = activity_label(event)
            if event.kind == "text_delta":
                panel.append_pending_text(event.text)
            elif event.kind == "tool_started":
                panel.reset_pending_text()
            if event.kind in ("request_sent", "tool_started", "tool_completed", "tool_call_delta"):
                panel.set_progress(label, tool_complete=event.kind == "tool_completed")
            if label:
                phase["text"] = label
                self.status.render_task()

        relay = StreamRelay(self, token, update)
        stream = True

        def lookup(outcome: str) -> None:
            self._lookup_finished.emit(token, outcome)

        def work(report: Callable[[str, float], None]) -> discussion.DiscussionResult:
            kwargs = _supported_keywords(discussion.continue_with_tools if first is not None
                                         else discussion.discuss, {
                "on_lookup": lookup,
                "on_event": relay.push,
                "stream": stream,
            })
            if first is not None:
                return discussion.continue_with_tools(config, first, token, report, **kwargs)
            return discussion.discuss(config, context, token, report, **kwargs)

        def accept(result: discussion.DiscussionResult) -> None:
            if token.cancelled and not result.cancelled:
                result = discussion.DiscussionResult(result.trace, result.sources, cancelled=True)
            if result.access_request:
                self._pending_access = _PendingAccess(config, panel.session, context, turn, result)
            self._receive_discussion(result, turn, counted_rounds=1 if first else 0)

        def interrupted() -> None:
            if token.cancelled:
                panel.abort_pending(keep_limited=True)
            else:
                panel.abort_pending(keep_limited=True)

        def done() -> None:
            relay.close()
            self._chat_token = None
            self.status.remove_task("chat", token)
            self.discussion_meter.set_usage(self.book.total_tokens, self.book.missing_usage)
            if self._writing_token is None:
                self._restore_status()

        self.chat_runner.run(work, pass_progress=True, cancel_token=token, on_success=accept,
                             on_error=lambda _: interrupted(), on_cancelled=interrupted, on_done=done)
        self.status.start_task("chat", token, lambda: TaskText(
            "AI 讨论", location=self._location(), stopping=token.cancelled, state=phase["text"]))

    def _receive_discussion(self, result: discussion.DiscussionResult, turn: DiscussionTurn,
                            *, counted_rounds: int) -> None:
        panel = self.revision_panel
        complete = bool(result.text.strip()) and not result.cancelled and not result.error and not result.notice
        self.book.record_discussion(result.trace, complete=complete, counted_rounds=counted_rounds)
        turn = replace(turn, sources=result.sources)
        if result.access_request:
            panel.offer_access(result.access_request, turn)
            return
        prefix = panel.pending_reply.content + "\n\n" if panel.pending_reply else ""
        if result.cancelled:
            panel.abort_pending(keep_limited=True)
        elif result.error:
            panel.abort_pending(keep_limited=True)
        elif result.notice:
            incomplete = result.trace.rounds and result.trace.rounds[-1].finish_reason in (
                "length", "content_filter")
            if incomplete:
                panel.abort_pending(keep_limited=False)
            else:
                panel.finish_pending(result.text or prefix + result.notice, turn)
        else:
            panel.finish_pending(result.text, turn)
        # 保存等待授权期间的有限答复时，作品中的会话是独立快照。任务结束后回到界面会话。
        self.book.conversations = panel.sessions

    def _writing_progress(self, text: str, _fraction: float) -> None:
        if self._writing_token is None or self._writing_token.cancelled:
            return
        self._writing_state = text
        self.status.set_summary(text)
        if self.status.selected_task() == "writing":
            self.status.render_task()

    def _request(self, key: str, label: str, messages: tuple[Message, ...],
                 accept: Callable[[str], bool], page: ContentPage, *, agentic: bool = False) -> None:
        try:
            config = api.get_config(self.selected_model())
        except (OSError, ValueError) as exc:
            self._error(f"{label} · 未发送请求", "模型配置不可用 · " + str(exc))
            return

        token = self._writing_token = CancelToken()
        self.problem.hide()
        stream = True
        phase = {"text": f"{label} · 正在发送请求"}

        def update(event: StreamEvent) -> None:
            text = phase_label(event)
            if event.kind == "text_delta":
                page.append_preview(event.text)
            if text:
                phase["text"] = f"{label} · {text}"
                self.status.set_summary(phase["text"])
                self.status.render_task()

        relay = StreamRelay(self, token, update)

        def generate(report: Callable[[str, float], None]) -> text_model.Reply:
            progress = lambda state: report(f"{label} · {state}", -1)
            if agentic:
                try:
                    generate_agent = direct_context.direct_generate
                    kwargs = _supported_keywords(generate_agent, {
                        "progress": lambda state: report(f"{label} · {state}", -1),
                        "stream": stream,
                        "on_event": relay.push,
                    })
                    return generate_agent(self.saved, self.stage, self.chapter_page.chapter.value(),
                                          config, token, **kwargs)
                except GenerationCancelled:
                    raise
                except Exception:
                    report(f"{label} · Agent 上下文失败，回退基础生成", -1)
            complete = text_model.complete
            kwargs = _supported_keywords(complete, {
                "progress": progress,
                "stream": stream,
                "on_event": relay.push,
            })
            return complete(config, messages, token, **kwargs)

        def finish(title: str, reason: str = "") -> None:
            relay.close()
            page.clear_preview()
            self._writing_token = None
            self._writing_state = ""
            self.status.remove_task("writing", token)
            self.discussion_meter.set_usage(self.book.total_tokens, self.book.missing_usage)
            if reason:
                self.problem.setText(f"{label} · {reason}")
                self.problem.show()
            self._system_result(title, reason, error=bool(reason))
            self._sync_controls()
            QTimer.singleShot(0, self, self._sync_controls)

        def cancelled() -> None:
            finish("已停止等待", "远端可能仍在处理，当前内容未改动")

        def failed(exc: BaseException) -> None:
            if token.cancelled:
                cancelled()
                return
            reason = str(exc) if isinstance(exc, ValueError) else "模型请求异常，请检查服务配置"
            finish(f"{label} · 请求失败", reason)

        def use_reply(reply: text_model.Reply) -> None:
            if token.cancelled:
                cancelled()
                return
            self.book.record(key, reply.request)
            if not reply.text.strip():
                finish(f"{label} · 未返回有效内容", reply.notice or "模型未返回可用正文")
            elif reply.notice:
                page.set_incomplete(reply.text)
                finish(f"{label} · 内容可能不完整", reply.notice)
            elif not accept(reply.text):
                finish(f"{label} · 未返回有效内容", "模型未返回可用正文")
            else:
                finish(f"{label}已生成 · 未保存")

        self._writing_state = f"{label} · 正在发送请求"
        self.status.set_summary(self._writing_state)
        self.status.start_task("writing", token, lambda: TaskText(
            f"生成{label}", location=self._location(), stopping=token.cancelled, state=self._writing_state))
        self.status.tasks.setCurrentIndex(self.status.tasks.findData("writing"))
        self.runner.run(generate, pass_progress=True, cancel_token=token,
                        on_success=use_reply, on_error=failed, on_cancelled=cancelled)

    def _sync_controls(self) -> None:
        for widget in (self.rail.new_button, self.rail.open_button):
            widget.setEnabled(not self.busy)
        for widget in (self.rail.model_combo, self.rail.config_button):
            widget.setEnabled(not self.busy and self._pending_access is None)
        self.parameters_page.setEnabled(not self.runner.busy)
        for stage in MATERIALS:
            self.pages[stage].source.setReadOnly(self.runner.busy)
        self.chapter_page.chapter.setEnabled(not self.runner.busy)
        self.chapter_page.chapter.style_button.setEnabled(not self.busy)
        self.chapter_page.editor.setReadOnly(self.runner.busy)
        self.revision_panel.set_busy(self.chat_runner.busy)
        self._buttons()

    def _location(self) -> str:
        return f"输出目录 {self.project.root}" if self.project else "尚未选择作品目录"

    def _idle(self) -> None:
        if self.dirty:
            self.status.set_dirty("作品未保存", self._location())
            last = f"\n上次操作 · {self._last_result[0]}" if self._last_result else ""
            self.status.set_summary("作品未保存" + last)
        elif self.project and self.project.legacy:
            self.status.set_idle(f"旧作品 · 保存将新建 {FILENAME}  ·  {self._location()}")
            self.status.set_summary("")
        else:
            self.status.set_idle(self._location())
            self.status.set_summary(self._last_result[0] if self._last_result else "")

    def _system_result(self, title: str, detail: str = "", *, error: bool = False) -> None:
        self._last_result = title, detail, error
        if self._writing_token is None:
            self.status.set_summary(title + (" · " + detail if detail else ""))
        self._restore_status()

    def _restore_status(self) -> None:
        if self._last_result is None:
            self._idle()
            return
        title, detail, error = self._last_result
        location = (detail + "  ·  " if detail else "") + self._location()
        if self.status.selected_task() is not None:
            self.status.set_context(title + " · " + location)
        elif title == "作品已保存" and self.dirty:
            self._idle()
        else:
            show = self.status.set_error if error else self.status.set_done
            show(title, location)

    def _error(self, title: str, reason: str) -> None:
        self.problem.setText(reason)
        self.problem.show()
        self._system_result(title, reason, error=True)

    # Feature 生命周期
    @property
    def busy(self) -> bool:
        return self.runner.busy or self.chat_runner.busy

    def enter(self) -> None:
        self.rail.refresh_model()

    def can_leave(self) -> bool:
        if self.busy:
            return True
        if not self._confirm_leave():
            return False
        if self.dirty:
            self._load(self.project, deepcopy(self.saved))
        return True

    def can_close(self) -> bool:
        return self._confirm_leave()

    def cancel_selected(self, channel: str | None) -> None:
        if channel == "chat" and self._chat_token is not None:
            self.chat_runner.cancel_current()
            self.revision_panel.set_progress("正在停止等待…")
        elif channel == "writing" and self._writing_token is not None:
            self.runner.cancel_current()
            self._writing_state = "正在停止等待…"
            self.status.set_summary(self._writing_state)
        self.status.render_task()

    def cancel_all(self) -> None:
        if self._pending_access:
            self._decide_access(self._pending_access.first.access_request, "cancelled")
        self.runner.cancel_current()
        self.chat_runner.cancel_current()
