"""手填作品参数。预设可改写，不联动覆盖作者已经填写的内容。"""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QGridLayout,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.config.story_options import GENRE_OPTIONS, THEME_OPTIONS, TONE_OPTIONS
from core.generation.novel import PARAMETERS
from core.gui import icons, theme
from core.gui.widgets import Card, LabeledRow, VScrollArea


def _combo(options: list[str]) -> QComboBox:
    combo = QComboBox()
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
        self.idea_edit.setMinimumHeight(110)
        self.idea_edit.textChanged.connect(self.changed)
        idea.add(self.idea_edit)
        layout.addWidget(idea, 1)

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
        self.setWidget(content)

    def _suggestions(self, genre: str) -> None:
        for key, options in (("theme", THEME_OPTIONS), ("tone", TONE_OPTIONS)):
            combo = self.combos[key]
            value = combo.currentText()
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItems(list(dict.fromkeys([*options.get(genre, ()), *options[""]])))
                combo.setCurrentIndex(-1)
                combo.setEditText(value)

    def set_values(self, values: dict[str, str]) -> None:
        with QSignalBlocker(self):
            self.idea_edit.setPlainText(values["idea"])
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
        return self.idea_edit.textCursor().selectedText().replace("\u2029", "\n")
