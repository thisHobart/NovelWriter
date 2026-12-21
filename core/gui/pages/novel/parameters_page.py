"""手填作品参数。预设可改写，不联动覆盖作者已经填写的内容。"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QSignalBlocker, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.config.story_options import GENRE_OPTIONS, THEME_OPTIONS, TONE_OPTIONS
from core.generation.novel import DEFAULT_PROSE_STYLE, PARAMETERS
from core.gui import icons, theme
from core.gui.widgets import Card, LabeledRow, VScrollArea, hint_label, secondary_button


class _PresetComboBox(QComboBox):
    """Editable preset selector with one owner for popup lifecycle."""

    def showPopup(self) -> None:
        # QComboBox.showPopup() can still open a view when the effective
        # enabled state comes from a disabled parent widget.
        if not self.isEnabled():
            return
        super().showPopup()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.EnabledChange and not self.isEnabled():
            self.hidePopup()
        super().changeEvent(event)


def _combo(options: list[str]) -> QComboBox:
    combo = _PresetComboBox()
    combo.setEditable(True)
    combo.setInsertPolicy(QComboBox.NoInsert)
    combo.addItems(options)
    combo.setCurrentIndex(-1)
    edit = combo.lineEdit()
    edit.setStyleSheet("border: none; padding: 0; background: transparent;")
    edit.setPlaceholderText("选择预设或直接填写")
    arrow = edit.addAction(icons.icon("chevron", theme.INK_600), QLineEdit.TrailingPosition)
    arrow.setToolTip("展开预设")
    arrow.triggered.connect(combo.showPopup)
    return combo


class ParametersPage(VScrollArea):
    changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(16)
        idea = Card("创作想法及要求", padding=(16, 10, 16, 14))
        self.idea_edit = QPlainTextEdit()
        self.idea_edit.setObjectName("NovelIdea")
        self.idea_edit.setAccessibleName(PARAMETERS["idea"])
        self.idea_edit.setTabChangesFocus(True)
        self.idea_edit.setPlaceholderText("想写一个怎样的故事？可以写下人物的处境、关键事件或想保留的细节。")
        self.idea_edit.setFixedHeight(116)
        self.idea_edit.textChanged.connect(self.changed)
        idea.add(self.idea_edit)
        layout.addWidget(idea)

        fields = Card("基本参数", padding=(18, 16, 18, 18))
        grid = QGridLayout()
        rows = LabeledRow(grid)
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("未命名作品")
        self.title_edit.textChanged.connect(self.changed)
        self.title_edit.setAccessibleName(PARAMETERS["novel_title"])
        rows.add(PARAMETERS["novel_title"], self.title_edit)
        self.combos = {
            "genre": _combo(["不限", *GENRE_OPTIONS]),
            "story_length": _combo(["短篇小说", "中篇小说", "长篇小说"]),
            "theme": _combo(list(THEME_OPTIONS[""])),
            "tone": _combo(["自然流畅", *TONE_OPTIONS[""]]),
        }
        for key, combo in self.combos.items():
            combo.setAccessibleName(PARAMETERS[key])
            rows.add(PARAMETERS[key], combo)
            combo.editTextChanged.connect(self.changed)
        self.combos["genre"].editTextChanged.connect(self._suggestions)
        fields.body.addLayout(grid)
        layout.addWidget(fields)

        self.reset_style_button = secondary_button("恢复默认目标")
        self.reset_style_button.clicked.connect(self._restore_style)
        self.style_enabled = QCheckBox("启用")
        self.style_enabled.setAccessibleName("启用正文文笔风格")
        self.style_enabled.setChecked(True)
        actions = QWidget()
        row = QHBoxLayout(actions)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        row.addWidget(self.style_enabled)
        row.addWidget(self.reset_style_button)
        style = Card("正文文笔风格", right=actions, padding=(16, 8, 16, 14), spacing=8)
        self.style_hint = style.add(hint_label(""))
        self.style_edit = QPlainTextEdit()
        self.style_edit.setObjectName("NovelIdea")
        self.style_edit.setAccessibleName("正文文笔风格")
        self.style_edit.setPlaceholderText("写下你希望的文笔，或点「恢复默认目标」从十个维度开始调整。")
        self.style_edit.setMinimumHeight(260)
        self.style_edit.setTabChangesFocus(True)
        self.style_edit.textChanged.connect(self._style_changed)
        self.style_enabled.toggled.connect(self._style_changed)
        style.add(self.style_edit)
        layout.addWidget(style, 1)
        self.setWidget(content)

    def _style_changed(self) -> None:
        enabled = self.style_enabled.isChecked()
        self.style_edit.setEnabled(enabled)
        self.reset_style_button.setEnabled(enabled and self.style_edit.toPlainText() != DEFAULT_PROSE_STYLE)
        self.style_hint.setText("正文生成使用已保存的文风，AI 讨论可按需查阅。清空后不附加要求。" if enabled else
                                "已关闭。保留下方文字，正文生成不使用，AI 讨论也无法查阅。")
        self.changed.emit()

    def _restore_style(self) -> None:
        # 一次替换，Ctrl+Z 可找回原来的自定义文风。
        self.style_edit.selectAll()
        self.style_edit.insertPlainText(DEFAULT_PROSE_STYLE)
        self.style_edit.moveCursor(QTextCursor.Start)
        self.style_edit.setFocus()

    def _suggestions(self, genre: str) -> None:
        for key, options in (("theme", THEME_OPTIONS), ("tone", TONE_OPTIONS)):
            combo = self.combos[key]
            value = combo.currentText()
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItems(list(dict.fromkeys([*options.get(genre, ()), *options[""]])))
                combo.setCurrentIndex(-1)
                combo.setEditText(value)

    def set_values(self, values: dict[str, str], prose_style: str = DEFAULT_PROSE_STYLE,
                   prose_style_enabled: bool = True) -> None:
        with QSignalBlocker(self):
            self.idea_edit.setPlainText(values["idea"])
            self.style_edit.setPlainText(prose_style)
            self.style_enabled.setChecked(prose_style_enabled)
            self.title_edit.setText(values["novel_title"])
            for key, combo in self.combos.items():
                combo.setEditText(values[key])

    def values(self) -> dict[str, str]:
        return {"idea": self.idea_edit.toPlainText(), "novel_title": self.title_edit.text(),
                **{key: combo.currentText() for key, combo in self.combos.items()}}

    def selection(self) -> str:
        focus = QApplication.focusWidget()
        if isinstance(focus, QLineEdit) and self.isAncestorOf(focus):
            return focus.selectedText()
        if isinstance(focus, QComboBox) and self.isAncestorOf(focus):
            return focus.lineEdit().selectedText()
        editor = self.style_edit if focus is self.style_edit else self.idea_edit
        return editor.textCursor().selectedText().replace("\u2029", "\n")
