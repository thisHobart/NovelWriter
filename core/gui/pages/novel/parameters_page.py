"""第 1 阶段的作品构想输入与 Markdown 预览。"""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtGui import QTextCursor, QTextOption
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.generation.novel import PARAMETERS
from core.gui.pages.novel.content_page import MaterialPreview, PromptDialog, _MaterialEditor
from core.gui.widgets import Card, LabeledRow, VScrollArea, secondary_button


class ParametersPage(VScrollArea):
    """作品标题、篇幅和一份可预览/编辑的 Markdown 构想。"""

    changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._extra_parameters: dict[str, str] = {"genre": "", "theme": "", "tone": ""}
        content = QWidget()
        layout = QVBoxLayout(content)
        self.content_layout = layout
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        fields = Card("基本参数", padding=(18, 14, 18, 14))
        grid = QGridLayout()
        rows = LabeledRow(grid)
        self.title_edit = QLineEdit()
        self.title_edit.setObjectName("NovelTitle")
        self.title_edit.setAccessibleName(PARAMETERS["novel_title"])
        self.title_edit.setPlaceholderText("未命名作品")
        self.length_combo = QComboBox()
        self.length_combo.setObjectName("NovelLength")
        self.length_combo.setAccessibleName(PARAMETERS["story_length"])
        self.length_combo.setEditable(True)
        self.length_combo.addItems(["短篇小说", "中篇小说", "长篇小说"])
        rows.add(PARAMETERS["novel_title"], self.title_edit)
        rows.add(PARAMETERS["story_length"], self.length_combo)
        fields.body.addLayout(grid)
        layout.addWidget(fields)

        modes = QButtonGroup(self)
        line = QHBoxLayout()
        line.setSpacing(4)
        self.preview_button = secondary_button("预览")
        self.edit_button = secondary_button("编辑")
        for button in (self.preview_button, self.edit_button):
            button.setObjectName("NovelMode")
            button.setCheckable(True)
            modes.addButton(button)
            line.addWidget(button)
        line.addStretch()
        layout.addLayout(line)

        self.views = QStackedWidget()
        self.preview = MaterialPreview(PARAMETERS["idea"])
        self.idea_edit = _MaterialEditor()
        self.idea_edit.setObjectName("NovelIdea")
        self.idea_edit.setAccessibleName(PARAMETERS["idea"] + " Markdown 原文")
        self.idea_edit.setPlaceholderText("写下你想创作的故事，支持 Markdown。")
        self.idea_edit.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.views.addWidget(self.preview)
        self.views.addWidget(self.idea_edit)
        layout.addWidget(self.views, 1)
        self.setWidget(content)

        self.preview_button.setChecked(True)
        self.edit_button.toggled.connect(self._switch_view)
        self.idea_edit.textChanged.connect(self._source_changed)
        self.title_edit.textChanged.connect(self.changed)
        self.length_combo.editTextChanged.connect(self.changed)
        self._preview_stale = False
        self.stream_preview: QPlainTextEdit | None = None
        self._stream_editing = False
        self._incomplete = ""
        self._generated_snapshot: str | None = None

    def _source_changed(self) -> None:
        self._preview_stale = True
        if self._generated_snapshot != self.idea_edit.toPlainText():
            self._generated_snapshot = None
        self.changed.emit()

    def _switch_view(self, editing: bool) -> None:
        if not editing and self._preview_stale:
            self.preview.render_source(self.idea_edit.toPlainText())
            self._preview_stale = False
        self.views.setCurrentWidget(self.idea_edit if editing else self.preview)
        if editing:
            self.idea_edit.setFocus()

    def set_values(self, values: dict[str, str], *_args: object) -> None:
        self._extra_parameters = {key: value for key, value in values.items()
                                  if key not in {"idea", "novel_title", "story_length"}}
        with QSignalBlocker(self.title_edit), QSignalBlocker(self.length_combo), QSignalBlocker(self.idea_edit):
            self.title_edit.setText(values.get("novel_title", ""))
            self.length_combo.setEditText(values.get("story_length", "短篇小说"))
            self.idea_edit.setPlainText(values.get("idea", ""))
        self.preview.render_source(self.idea_edit.toPlainText())
        self._preview_stale = False
        self._generated_snapshot = None
        self.preview_button.setChecked(True)

    def values(self) -> dict[str, str]:
        return {**self._extra_parameters, "idea": self.idea_edit.toPlainText(),
                "novel_title": self.title_edit.text(), "story_length": self.length_combo.currentText()}

    def apply_generated_idea(self, markdown: str) -> None:
        # 通过可撤销编辑操作替换，Ctrl+Z 可以退回生成前的手写稿。
        self.idea_edit.selectAll()
        self.idea_edit.insertPlainText(markdown)
        self.idea_edit.moveCursor(QTextCursor.Start)
        self._generated_snapshot = markdown
        self.preview.render_source(markdown)
        self._preview_stale = False
        self.preview_button.setChecked(True)
        self.views.setCurrentWidget(self.preview)

    def append_preview(self, text: str) -> None:
        if self.stream_preview is None:
            self._stream_editing = self.edit_button.isChecked()
            self.stream_preview = QPlainTextEdit()
            self.stream_preview.setReadOnly(True)
            self.stream_preview.setObjectName("NovelMaterial")
            self.preview_button.setEnabled(False)
            self.edit_button.setEnabled(False)
            self.views.hide()
            self.content_layout.addWidget(self.stream_preview, 1)
        cursor = QTextCursor(self.stream_preview.document())
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(text)

    def clear_preview(self) -> None:
        if self.stream_preview is None:
            return
        self.stream_preview.deleteLater()
        self.stream_preview = None
        self.preview_button.setEnabled(True)
        self.edit_button.setEnabled(True)
        self.edit_button.setChecked(self._stream_editing)
        self.views.show()

    @property
    def generated_idea_unchanged(self) -> bool:
        return self._generated_snapshot is not None and self._generated_snapshot == self.idea_edit.toPlainText()

    def set_incomplete(self, text: str) -> None:
        self._incomplete = text

    def selection(self) -> str:
        if self.stream_preview is not None:
            return ""
        cursor = self.idea_edit.textCursor() if self.edit_button.isChecked() else self.preview.textCursor()
        return cursor.selectedText().replace("\u2029", "\n")

    def show_incomplete(self) -> None:
        if self._incomplete.strip():
            dialog = PromptDialog("未完成的回复", "以下内容未写入作品。", (), self, text=self._incomplete)
            try:
                dialog.exec()
            finally:
                dialog.deleteLater()
