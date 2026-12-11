# -*- coding: utf-8 -*-
"""小说创作：左侧步骤栏 + 页面堆栈。

装配页面、在页面间跳转、把页面的任务请求交给自己的 TaskRunner、把工作流状态分发给
步骤栏与总览页。业务逻辑一律在 services/ 与 core/ 里。主窗只通过 core.gui.feature 里
约定的几件事和这里打交道。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QMessageBox,
    QSplitter,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.common.api_providers import PROVIDER_LABELS, configuration_status
from core.generation.ai_helper import (
    DEFAULT_API_MODEL,
    get_available_backends,
    get_supported_models,
)
from core.generation.errors import DEEPSEEK_BALANCE_DETAIL, DEEPSEEK_BALANCE_TITLE, is_deepseek_balance_error
from core.generation.lore_repository import LoreRepository
from core.generation.lore_run import attention_receipts
from core.generation.parameters import creation_parameters, normalize_parameters
from core.generation.revision_chat import make_quote
from core.generation.scene_pipeline import SCENE_PLAN_SAVED_PREFIX
from core.generation.stage_pipeline import load_stage_parameters
from core.generation.story_ledger import source_hash
from core.generation.workflow_status import (
    BLOCKED,
    COMPLETE,
    PARTIAL,
    assess_workflow,
)
from core.gui.model_config_dialog import ModelConfigDialog
from core.gui.pages.novel.chapter_writing_page import ChapterWritingPage
from core.gui.pages.novel.lore_page import LorePage
from core.gui.pages.novel.parameters_page import ParametersPage
from core.gui.pages.novel.revision_panel import RevisionPanel, _python_offset
from core.gui.pages.novel.scene_plan_page import ScenePlanPage
from core.gui.pages.novel.services.step_runner import GenerationWork
from core.gui.pages.novel.stage_base import StagePage
from core.gui.pages.novel.step_rail import StepRail, StepState
from core.gui.pages.novel.structure_page import StructurePage
from core.gui.pages.novel.workflow_page import WorkflowPage
from core.gui.task_runner import TaskRunner

if TYPE_CHECKING:
    from core.gui.feature import FeatureHost

logger = logging.getLogger("core.gui.novel")


def _lore_notes(value) -> list:
    """世界设定生成结果里的检查备注（信息不足、无法判断的条目），不算待修改。"""
    if not isinstance(value, dict):
        return []
    notes = [note for item in value.get("lore_results", []) or [] if isinstance(item, dict)
             for note in item.get("notes", [])]
    for child in value.values():
        if isinstance(child, dict):
            notes.extend(_lore_notes(child))
    return list(dict.fromkeys(notes))

STAGE_NAMES = {
    "lore": "世界设定",
    "structure": "故事结构",
    "scenes": "场景规划",
    "chapters": "章节撰写",
}


class NovelWorkspace(QWidget):
    def __init__(self, host: FeatureHost, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.host = host
        self.status = host.status
        self.runner = TaskRunner(logger)
        self._refreshing = False   # 防止 artifacts_changed 与 refresh_all 互相递归

        # The window shows the rail at its left edge while the novel is open.
        self.rail = StepRail()
        self.side_panel = self.rail
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget()

        self.pages: Dict[str, QWidget] = {}
        self._build_pages()
        self.revision_panel = RevisionPanel(self.selected_model, self._revision_context, self._can_apply_revision)
        self.revision_panel.direct_quote = self._visible_quote
        self.revision_panel.artifacts_changed.connect(self.refresh_all)
        self._splitter = QSplitter(Qt.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.addWidget(self.stack)
        self._splitter.addWidget(self.revision_panel)
        self.revision_panel.setMaximumWidth(520)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 0)
        self._splitter.setSizes([810, 340])
        self._splitter.splitterMoved.connect(lambda *_: self._fit_inspector())
        layout.addWidget(self._splitter)
        self._wire()
        self._populate_backends()
        self._navigate("workflow")
        self.revision_panel.set_project(self.output_dir())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_inspector()

    def _fit_inspector(self) -> None:
        page = self.stack.currentWidget()
        if isinstance(page, StagePage):
            page.set_compact_inspector(self.stack.width() < 930)

    def _revision_context(self):
        stage = self._current_key()
        path = None
        if stage == "chapters":
            kind, number = self.chapter_page._selected
            chapter = next((item for item in self.chapter_page._chapters if item.number == number), None)
            path = chapter.path if chapter and kind == "chapter" else None
        elif stage == "scenes":
            row = self.scene_page.plan_list.currentRow()
            plans = self.scene_page._plans
            path = plans[row].path if 0 <= row < len(plans) else None
        root = Path(self.output_dir()).resolve()
        return stage, Path(path).resolve().relative_to(root).as_posix() if path else None

    def _chapter_quote(self):
        stage, relative = self._revision_context()
        cursor = self.chapter_page.prose.textCursor()
        if stage != "chapters" or not relative or not cursor.hasSelection():
            return None
        doc = cursor.document()
        start = doc.findBlock(cursor.selectionStart())
        end = doc.findBlock(cursor.selectionEnd())
        if start.blockNumber() == 0:
            return None
        try:
            raw = (Path(self.output_dir()) / relative).read_text(encoding="utf-8")
            version = self.chapter_page.prose.property("revisionVersion")
            if source_hash(raw) != version:
                return None
            lines = []
            offset = 0
            for line in raw.splitlines(keepends=True):
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    lines.append((offset + len(line) - len(line.lstrip()), stripped))
                offset += len(line)
            first, last = lines[start.blockNumber() - 1], lines[end.blockNumber() - 1]
            if first[1] != start.text() or last[1] != end.text():
                return None
            return make_quote(
                self.output_dir(), relative, None,
                first[0] + _python_offset(first[1], cursor.selectionStart() - start.position()),
                last[0] + _python_offset(last[1], cursor.selectionEnd() - end.position()),
                version=version,
            )
        except (OSError, IndexError, ValueError):
            return None

    def _visible_quote(self):
        if self._current_key() == "chapters":
            return self._chapter_quote()
        root = Path(self.output_dir()).resolve()
        found = []
        for view in self.stack.currentWidget().findChildren(QTextEdit):
            source = view.property("revisionSource")
            if not source or not view.isVisible() or not view.textCursor().hasSelection():
                continue
            path = Path(source)
            path = (path if path.exists() else root / path).resolve()
            snippet = view.textCursor().selectedText().replace("\u2029", "\n")
            try:
                relative = path.relative_to(root).as_posix()
                raw = path.read_text(encoding="utf-8")
                version = view.property("revisionVersion")
                if snippet.strip() and source_hash(raw) == version and raw.count(snippet) == 1:
                    start = raw.index(snippet)
                    found.append(make_quote(root, relative, None, start, start + len(snippet),
                                            version=version))
            except (OSError, ValueError):
                continue
        return found[0] if len(found) == 1 else None

    def _can_apply_revision(self) -> bool:
        if self.runner.busy:
            self.status.set_dirty("已有生成任务在运行", "生成结束后可应用改稿。")
            return False
        return self.lore_page.resolve_draft()

    # ================================================== 主窗调用（见 core.gui.feature）
    @property
    def busy(self) -> bool:
        return self.runner.busy

    def enter(self) -> None:
        self.rail.set_work_title(self.parameters_page.parameters().get("novel_title", ""))
        self._navigate(self._current_key())
        self.refresh_all()

    def can_leave(self) -> bool:
        if not self.lore_page.resolve_draft():
            return False
        if self.parameters_page.dirty:
            answer = QMessageBox.question(self, "小说参数尚未保存", "是否保存当前小说参数？",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
            if answer == QMessageBox.Cancel:
                return False
            if answer == QMessageBox.Save and not self.parameters_page.save():
                return False
            if answer == QMessageBox.Discard:
                self.parameters_page.load()
        if not self.revision_panel.flush():
            return False
        # A hidden workspace must not start an index refresh while another
        # workspace owns the window. enter() schedules a fresh pass on return.
        self.revision_panel.close_index()
        return True

    def can_close(self) -> bool:
        if self.revision_panel.saving_artifact:
            return False
        if not self.lore_page.resolve_draft() or not self.revision_panel.flush():
            return False
        self.revision_panel.runner.cancel_current()
        self.revision_panel.close_index()
        return True

    def cancel_selected(self, _channel: str | None) -> None:
        self.runner.cancel_current()

    def cancel_all(self) -> None:
        self.runner.cancel_current()

    def model_settings_changed(self) -> None:
        self._refresh_key_status()

    # ================================================== 装配
    def _build_pages(self) -> None:
        self.workflow_page = WorkflowPage()
        self.parameters_page = ParametersPage(
            get_backend=lambda: self.rail.backend_combo.currentText(),
            get_model=self.selected_model,
        )
        self.lore_page = LorePage()
        self.structure_page = StructurePage()
        self.scene_page = ScenePlanPage()
        self.chapter_page = ChapterWritingPage()

        for key, page in [
            ("workflow", self.workflow_page),
            ("parameters", self.parameters_page),
            ("lore", self.lore_page),
            ("structure", self.structure_page),
            ("scenes", self.scene_page),
            ("chapters", self.chapter_page),
        ]:
            self.pages[key] = page
            self.stack.addWidget(page)

    @property
    def stage_pages(self):
        return [self.workflow_page, self.lore_page, self.structure_page,
                self.scene_page, self.chapter_page]

    def _wire(self) -> None:
        self.workflow_page.video_requested.connect(lambda: self.host.open_feature("video"))
        self.runner.task_started.connect(lambda _: self.workflow_page.video_button.setEnabled(False))
        self.runner.task_finished.connect(lambda: self.workflow_page.video_button.setEnabled(True))
        self.rail.step_selected.connect(self._on_step_selected)
        self.rail.configuration_requested.connect(self._configure_model)
        self.runner.progress.connect(self._on_task_progress)
        self.runner.task_finished.connect(self.chapter_page.finish_generation_progress)
        self.runner.task_started.connect(lambda _: self.lore_page.set_generation_busy(True))
        self.runner.task_finished.connect(lambda: self.lore_page.set_generation_busy(False))

        page = self.parameters_page
        page.dirty_changed.connect(self._on_dirty_changed)
        page.saved.connect(self._on_saved)
        page.output_dir_changed.connect(self._on_output_dir_changed)
        page.work_title_changed.connect(self.rail.set_work_title)
        page.operation_failed.connect(self.status.set_error)
        page.model_loaded.connect(self._restore_model)
        self.chapter_page.quality_mode_changed.connect(page.set_quality_mode)
        self.lore_page.title_chosen.connect(self._use_title)

        for stage in self.stage_pages:
            stage.task_requested.connect(self._on_task_requested)
            stage.navigate_requested.connect(self._navigate)
            stage.status_message.connect(self._on_status_message)
            stage.artifacts_changed.connect(self.refresh_all)

    def _populate_backends(self) -> None:
        backends = list(get_available_backends()) or ["api"]
        models = list(get_supported_models()) or [DEFAULT_API_MODEL]

        self.rail.backend_combo.addItems([str(b) for b in backends])
        for model in models:
            self.rail.model_combo.addItem(PROVIDER_LABELS.get(model, model), model)
        self._restore_model(getattr(self.parameters_page, "loaded_model", ""))
        self.rail.model_changed.connect(self._on_model_changed)

    # ================================================== 模型服务
    def selected_model(self) -> str:
        """The model service this novel work uses; saved with its parameters."""
        return self.rail.model_combo.currentData() or DEFAULT_API_MODEL

    def _restore_model(self, model: str) -> None:
        combo = self.rail.model_combo
        index = combo.findData(model)
        blocked = combo.blockSignals(True)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(blocked)
        self._sync_model_selection()

    def _sync_model_selection(self) -> None:
        for page in self.stage_pages:
            page.model = self.selected_model()
        self._refresh_key_status()

    def _on_model_changed(self, _text: str) -> None:
        self._sync_model_selection()
        self.parameters_page._mark_dirty()

    def _refresh_key_status(self) -> None:
        ok, detail = configuration_status(self.selected_model())
        self.rail.set_key_status(ok, "配置已就绪" if ok else "配置不完整")
        self.rail.key_status.setToolTip(detail)
        self.rail.model_combo.setToolTip(detail)

    def _configure_model(self) -> None:
        if self.runner.busy:
            return
        dialog = ModelConfigDialog(self.selected_model(), self, disable_transitions=True)
        try:
            if dialog.exec() == QDialog.Accepted:
                index = self.rail.model_combo.findData(dialog.selected_provider())
                self.rail.model_combo.setCurrentIndex(index)
                self._sync_model_selection()
                self.host.model_settings_saved()
                self.status.set_done("模型配置已保存", "已生效，将用于下一次生成任务")
        finally:
            dialog.deleteLater()

    # ================================================== 任务
    def _choose_generation_parameters(self):
        stored = load_stage_parameters(self.output_dir())
        current = normalize_parameters(stored, self.parameters_page.parameters())
        use_saved = False
        # 只在作品参数（标题、题材、篇幅、主题、基调）真的和已保存的不同时才问；
        # 只改了质量闭环、模型这类运行设置，直接用当前填写。
        if not stored or creation_parameters(current) != creation_parameters(stored):
            box = QMessageBox(self)
            box.setWindowTitle("作品参数尚未保存")
            box.setText("当前填写与已保存参数不同，请选择本次生成使用的版本。")
            save = box.addButton("保存并生成", QMessageBox.AcceptRole)
            old = box.addButton("使用已保存参数", QMessageBox.ActionRole)
            old.setEnabled(bool(stored))
            box.addButton("取消", QMessageBox.RejectRole)
            box.exec()
            if box.clickedButton() is save:
                if not self.parameters_page.save():
                    self._navigate("parameters")
                    return None
                chosen = load_stage_parameters(self.output_dir())
            elif box.clickedButton() is old and stored:
                chosen, use_saved = stored, True
            else:
                return None
        else:
            chosen = current
        chosen = normalize_parameters(chosen, {
            "model": self.selected_model(), "backend": self.rail.backend_combo.currentText(),
        })
        return chosen, use_saved

    def _on_task_requested(self, work: Callable, busy_button, busy_text: str,
                           on_success: Optional[Callable]) -> None:
        if self.revision_panel.saving_artifact:
            self.status.set_dirty("正在保存会话改稿", "改稿保存完成后可继续生成。")
            return
        if self.runner.busy:
            self.status.set_dirty("已有任务在运行", "同一时刻只允许一个生成任务，请先等待或点「停止」。")
            return

        if not self.lore_page.resolve_draft():
            return
        use_saved = False
        if isinstance(work, GenerationWork):
            try:
                selection = self._choose_generation_parameters()
                if selection is None:
                    return
                snapshot, use_saved = selection
                work = work.bind_parameters(snapshot)
            except (OSError, ValueError) as exc:
                self.status.set_error("参数无法用于生成", str(exc))
                self._navigate("parameters")
                return
        # 覆盖人工修改不再弹确认框：世界设定的每次改动都记进改动记录，页面上可以「撤回」。

        self.status.set_busy(busy_text, ("本次使用已保存参数 · " if use_saved else "") + f"输出目录 {self.output_dir()}")

        def success(value) -> None:
            if on_success:
                on_success(value)
            # on_success 通常会刷新产物；完成提示必须最后设置，否则 refresh_all()
            # 会立即把它覆盖成“空闲”。
            from core.generation.parameter_compliance import collect_parameter_warnings
            warnings = collect_parameter_warnings(value)
            def statuses(item):
                if not isinstance(item, dict):
                    return []
                return [item.get("status")] + [s for v in item.values() if isinstance(v, dict) for s in statuses(v)]
            states = statuses(value)
            outcome = next((s for s in ("draft", "needs_changes", "unchecked") if s in states), None)
            if outcome == "draft":
                self.status.set_dirty("草稿已保留，可继续修改", "；".join(warnings))
            elif outcome == "unchecked":
                self.status.set_dirty("已生成，检查未完成", "；".join(warnings))
            elif warnings or outcome == "needs_changes":
                self.status.set_dirty("已生成，待修改", "；".join(warnings))
            else:
                notes = _lore_notes(value)
                self.status.set_done("任务已完成" + (f" · 有 {len(notes)} 条检查备注" if notes else ""),
                                     busy_text.rstrip("…"))

        def error(exc: BaseException) -> None:
            self.refresh_all()
            if is_deepseek_balance_error(exc):
                self.status.set_error(DEEPSEEK_BALANCE_TITLE, DEEPSEEK_BALANCE_DETAIL)
            else:
                self.status.set_error("任务失败", str(exc) or type(exc).__name__)
            logger.error(
                "任务失败：%s",
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

        def cancelled() -> None:
            self.refresh_all()
            self.status.set_dirty("任务已取消", "可在当前阶段查看 AI 生成稿。")

        self.runner.run(
            work,
            disable=[self.rail.backend_combo, self.rail.model_combo, self.rail.config_button,
                     self.parameters_page.output_dir_edit, self.parameters_page.browse_button],
            busy_button=busy_button,
            busy_text=busy_text,
            pass_progress=True,
            on_success=success,
            on_error=error,
            on_cancelled=cancelled,
        )

    def _on_status_message(self, kind: str, text: str) -> None:
        {
            "info": lambda: self.status.set_idle(text),
            "warn": lambda: self.status.set_dirty("提示", text),
            "error": lambda: self.status.set_error("出错", text),
            "done": lambda: self.status.set_done("完成", text),
        }.get(kind, lambda: self.status.set_idle(text))()

    def _use_title(self, title: str) -> None:
        """「候选标题」里点了「用作作品标题」：填进作品参数并保存，状态栏写明原标题。"""
        page = self.parameters_page
        previous = page.title_edit.text().strip()
        if title == previous:
            self.status.set_done("作品标题未变", f"当前标题已经是「{title}」")
            return
        had_other_edits = page.dirty
        page.title_edit.setText(title)
        if had_other_edits:
            # 作品参数页还有别的没保存的修改，不替作者一起保存。
            self.status.set_dirty("作品标题已填入", f"「{title}」（原来是「{previous}」）· 作品参数页还有未保存的修改，保存后生效")
        elif page.save():
            self.status.set_done("作品标题已改为「" + title + "」", f"原来是「{previous}」，可在作品参数页改回")

    def _on_task_progress(self, text: str, fraction: float) -> None:
        """Show progress and refresh stage state when an artifact is saved."""
        self.status.set_progress(text, fraction)
        if text.startswith(SCENE_PLAN_SAVED_PREFIX):
            self.refresh_all(scene_checkpoint=True)
        if self.chapter_page.handle_generation_progress(text):
            self.revision_panel.queue_index()

    # ================================================== 路由
    def _current_key(self) -> str:
        current = self.stack.currentWidget()
        return next((key for key, page in self.pages.items() if page is current), "workflow")

    def _navigate(self, key: str) -> None:
        if key not in self.pages:
            return
        if key != "lore" and not self.lore_page.resolve_draft():
            self.rail.set_active("lore")
            return
        self.rail.set_active(key)
        self.stack.setCurrentWidget(self.pages[key])
        page = self.pages[key]
        if isinstance(page, StagePage):
            page.set_output_dir(self.output_dir())
        if page is self.chapter_page:
            page.set_quality_mode(self.parameters_page.quality_mode())
        self._fit_inspector()

    def _on_step_selected(self, key: str) -> None:
        if key.startswith("blocked:"):
            stage = key.split(":", 1)[1]
            state = self._stage_states().get(stage)
            self.status.set_blocked(
                f"{STAGE_NAMES.get(stage, stage)}被阻塞",
                state.detail if state else "请先完成前置阶段。",
            )
            # 被阻塞也允许进入：页面本身会画出阻塞空态并给出解法
            self._navigate(stage)
            return
        self._navigate(key)

    # ================================================== 状态
    def output_dir(self) -> str:
        return self.parameters_page.output_dir()

    def _stage_states(self) -> Dict[str, StepState]:
        """以磁盘产物为准评估四个生成阶段。"""
        output_dir = self.output_dir()
        states: Dict[str, StepState] = {}
        for stage, result in (assess_workflow(output_dir) or {}).items():
            if result.state == COMPLETE:
                states[stage] = StepState("complete", "已完成", True)
            elif result.state == PARTIAL:
                progress = (f" {result.done}/{result.total}"
                            if getattr(result, "total", 0) else "")
                detail = getattr(result, "detail", "") or f"部分完成{progress}"
                states[stage] = StepState("partial", detail, True)
            elif result.state == BLOCKED:
                states[stage] = StepState(
                    "blocked", getattr(result, "detail", "") or "需先完成前置阶段", False)
            else:
                states[stage] = StepState("idle", "未开始", True)
        try:
            pending = LoreRepository(output_dir).review_status().get("pending", {})
            for stage in {item["stage"] for item in pending.values()}:
                if stage in states:
                    states[stage].detail += " · 设定已修改，待核对"
        except (OSError, ValueError):
            pass
        attention = len(attention_receipts(output_dir))
        if attention and "lore" in states:
            states["lore"].detail += f" · {attention} 份待处理"
        return states

    def refresh_all(self, *, scene_checkpoint: bool = False) -> None:
        """产物或输出目录变化后的统一刷新入口。

        页面 refresh() 里可能再发 artifacts_changed（总览页就是这么做的），
        这里用一个重入标志挡掉，避免一次刷新变成一串磁盘扫描。
        """
        if self._refreshing:
            return
        self._refreshing = True
        try:
            self._refresh_all(scene_checkpoint=scene_checkpoint)
        finally:
            self._refreshing = False

    def _refresh_all(self, *, scene_checkpoint: bool = False) -> None:
        output_dir = self.output_dir()
        self.revision_panel.queue_index()
        if not self.runner.busy:
            try:
                LoreRepository(output_dir).recover_pending()
            except Exception as exc:
                self.status.set_error("无法恢复设定保存状态", str(exc))
                return
        states = self._stage_states()

        saved = os.path.exists(os.path.join(output_dir, "system", "parameters.txt"))
        self.rail.set_step_state(
            "parameters",
            StepState("complete" if saved else "idle",
                      "已保存" if saved else "未保存", True),
        )
        for stage, state in states.items():
            self.rail.set_step_state(stage, state)

        for page in self.stage_pages:
            page.output_dir = output_dir
            state = states.get(page.stage_key)
            needs_review = state and "设定已修改，待核对" in state.detail
            page.lore_review_notice.setText("设定已修改，待核对。已有内容保留，可继续生成；请到「世界设定 → 待核对」查看影响范围。" if needs_review else "")
            page.lore_review_notice.setVisible(bool(needs_review))
        self.chapter_page.set_quality_mode(self.parameters_page.quality_mode())
        self.workflow_page.set_states(states)

        current = self.stack.currentWidget()
        if current is self.scene_page and scene_checkpoint:
            self.scene_page.refresh(keep_action=True)
        elif isinstance(current, StagePage) and current is not self.workflow_page:
            current.refresh()

        if not self.runner.busy:
            self.status.set_idle(f"输出目录 {output_dir}")

    def _on_output_dir_changed(self, _path: str) -> None:
        if not self.lore_page.resolve_draft():
            self.parameters_page.output_dir_edit.setText(self.lore_page.output_dir)
            return
        if not self.revision_panel.set_project(self.output_dir()):
            self.parameters_page.output_dir_edit.setText(str(self.revision_panel.store.root))
            return
        self.refresh_all()

    def _on_dirty_changed(self, dirty: bool) -> None:
        if dirty:
            self.status.set_dirty(
                "参数已修改，尚未保存",
                "改动题材 / 篇幅会使已生成的下游产物与当前参数不一致",
            )
        elif not self.runner.busy:
            self.status.set_idle(f"输出目录 {self.output_dir()}")

    def _on_saved(self, path: str) -> None:
        if not path:
            errors = self.parameters_page.validate()
            self.status.set_error(
                "保存失败", "；".join(errors.values()) or "写入参数文件时出错，详见日志")
            return
        self.refresh_all()
        self.status.set_done("参数已保存", path)
