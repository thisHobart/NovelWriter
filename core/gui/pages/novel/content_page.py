"""直接显示 Markdown 材料，按章编辑纯文本正文。"""
from __future__ import annotations

import re

from PySide6.QtCore import QMimeData, QSignalBlocker, Qt, QUrl, Signal
from PySide6.QtGui import (
    QFont, QImage, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextDocument, QTextFormat, QTextOption,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QMenu,
    QSpinBox,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.generation.novel import Message
from core.generation.writing import display_messages
from core.gui import theme
from core.gui.widgets import body_label, secondary_button


def _preview_markdown(source: str) -> str:
    """兼容模型常用的中文标签和单换行。只处理显示副本。"""
    lines = source.strip("\r\n").splitlines()
    if (len(lines) >= 2 and lines[0].strip().lower() in ("```markdown", "```md")
            and lines[-1].strip() == "```"):
        lines = lines[1:-1]
    fence = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            continue
        if not stripped or line.startswith(("    ", "\t")):
            continue
        # Qt 会把「**目标：**回家」按字面量显示，把冒号移到加粗范围外。
        parts = line.split("`")
        for i in range(0, len(parts), 2):
            parts[i] = re.sub(r"(?<!\\)\*\*([^*]+?)([：:])\*\*(?=\S)", r"**\1**\2", parts[i])
        line = "`".join(parts)
        lines[index] = line if line.endswith(("  ", "\\")) else line + "  "
    return "\n".join(lines)


class MaterialPreview(QTextEdit):
    """只读显示作品内的 Markdown，禁止从文档中的链接加载外部资源。"""

    def __init__(self, title: str) -> None:
        super().__init__()
        self.setObjectName("NovelMaterial")
        self.setAccessibleName(title + "预览")
        self.setReadOnly(True)
        self.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setTabChangesFocus(True)

    def loadResource(self, resource_type: int, url: QUrl) -> QImage:
        return QImage()

    def render_source(self, source: str) -> None:
        document = self.document()
        document.setMarkdown(
            _preview_markdown(source), QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML
        )
        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        block = document.begin()
        while block.isValid():
            cursor.setPosition(block.position())
            # Qt 在引用块紧接表格时会给左上角表头插入空段并丢失粗体。
            if not block.text() and block.previous().blockFormat().intProperty(QTextFormat.BlockQuoteLevel):
                table = cursor.currentTable()
                if (table is not None and cursor.position() == table.firstPosition()
                        and block.next().position() < table.cellAt(0, 0).lastCursorPosition().position()):
                    cursor.deleteChar()
                    cursor.select(QTextCursor.BlockUnderCursor)
                    bold = QTextCharFormat()
                    bold.setFontWeight(QFont.Bold)
                    cursor.mergeCharFormat(bold)
                    cursor.clearSelection()
                    block = cursor.block()
            fmt = block.blockFormat()
            fmt.setLineHeight(145, QTextBlockFormat.ProportionalHeight.value)
            if fmt.headingLevel() and block != document.begin():
                fmt.setTopMargin(theme.SP[3])
            fmt.setBottomMargin(theme.SP[1] if block.textList() else theme.SP[2])
            cursor.setPosition(block.position())
            cursor.setBlockFormat(fmt)
            block = block.next()
        cursor.endEditBlock()
        self.moveCursor(QTextCursor.Start)


REPLY_MARKDOWN = "application/x-novelwriter-reply-markdown"


class _MaterialEditor(QPlainTextEdit):
    def insertFromMimeData(self, source: QMimeData) -> None:
        if source.hasFormat(REPLY_MARKDOWN):
            self.insertPlainText(bytes(source.data(REPLY_MARKDOWN)).decode("utf-8"))
        else:
            super().insertFromMimeData(source)


class ContentPage(QWidget):
    material_changed = Signal(str, str)

    def __init__(self, stage: str, title: str) -> None:
        super().__init__()
        self.stage = stage
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        self.chapter = QSpinBox() if stage == "chapters" else None
        if self.chapter is not None:
            line = QHBoxLayout()
            self.chapter.setRange(1, 2_147_483_647)
            self.chapter.setKeyboardTracking(False)
            self.chapter.setPrefix("第 ")
            self.chapter.setSuffix(" 章")
            self.chapter.setAccessibleName("正文章号")
            self.chapter.setObjectName("NovelChapter")
            self.chapter.setFixedWidth(180)
            self.chapter.setMinimumHeight(46)
            line.addWidget(self.chapter)
            self.chapter_total = QLabel("共 1 章")
            self.chapter_total.setObjectName("Secondary")
            line.addWidget(self.chapter_total)
            self.chapter_list_button = secondary_button("章节列表")
            self.chapter_list_button.setObjectName("NovelChapterList")
            self.chapter_list_button.clicked.connect(self.show_chapter_list)
            line.addWidget(self.chapter_list_button)
            line.addStretch()
            layout.addLayout(line)
            self.editor = QPlainTextEdit()
            self.editor.setObjectName("NovelProse")
            self.editor.setAccessibleName(title)
            self.editor.setTabChangesFocus(True)
            self.editor.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
            self.editor.setPlaceholderText("在这里写本章正文，或根据场景规划和已保存的前文生成这一章。")
            layout.addWidget(self.editor, 1)
            return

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
        self.editor = MaterialPreview(title)
        self.editor.setPlaceholderText(f"点击「编辑」手写{title}，或点击「生成」。")
        self.source = _MaterialEditor()
        self.source.setObjectName("NovelMaterial")
        self.source.setAccessibleName(title + " Markdown 原文")
        self.source.setPlaceholderText(f"在这里编辑{title}，支持 Markdown。")
        self.source.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.views.addWidget(self.editor)
        self.views.addWidget(self.source)
        layout.addWidget(self.views, 1)
        self.preview_button.setChecked(True)
        self.edit_button.toggled.connect(self._switch_view)
        self.source.textChanged.connect(self._source_changed)
        self._preview_stale = False

    def set_chapter_catalog(self, entries: list[tuple[int, str, bool]]) -> None:
        """更新章节列表。条目为章节号、标题和是否已有正文。"""
        normalized = sorted({int(number): (title.strip(), bool(has_body))
                             for number, title, has_body in entries if int(number) > 0}.items())
        if self.chapter is None:
            return
        self._chapter_catalog = normalized
        self.chapter_total.setText(f"共 {len(normalized)} 章")

    def show_chapter_list(self) -> None:
        if self.chapter is None:
            return
        menu = self._chapter_menu()
        menu.exec(self.chapter_list_button.mapToGlobal(self.chapter_list_button.rect().bottomLeft()))

    def _chapter_menu(self) -> QMenu:
        menu = QMenu(self)
        for number, (title, has_body) in self._chapter_catalog:
            label = f"第 {number} 章"
            if title:
                label += f"  {title}"
            if has_body:
                label += "  ✓"
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(number == self.chapter.value())
            action.triggered.connect(lambda _checked=False, value=number: self.chapter.setValue(value))
        if not menu.actions():
            menu.addAction("暂无章节").setEnabled(False)
        return menu

    def load_material(self, text: str) -> None:
        """只在载入作品或接收新稿时重置编辑器和撤销记录。"""
        with QSignalBlocker(self.source):
            self.source.setPlainText(text)
        self._preview_stale = False
        self.editor.render_source(text)
        self.preview_button.setChecked(True)

    def _source_changed(self) -> None:
        self._preview_stale = True
        self.material_changed.emit(self.stage, self.source.toPlainText())

    def _switch_view(self, editing: bool) -> None:
        if not editing and self._preview_stale:
            self.editor.render_source(self.source.toPlainText())
            self._preview_stale = False
        self.views.setCurrentWidget(self.source if editing else self.editor)
        if editing:
            self.source.setFocus()

    def selection(self) -> str:
        if self.chapter is None:
            if self.edit_button.isChecked():
                return self.source.textCursor().selectedText().replace("\u2029", "\n")
            return self.editor.textCursor().selection().toPlainText().strip("\n")
        return self.editor.textCursor().selectedText().replace("\u2029", "\n")


class PromptDialog(QDialog):
    def __init__(self, title: str, detail: str, messages: tuple[Message, ...], parent: QWidget,
                 *, text: str | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(780, 620)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        meta = body_label("", wrap=True)
        meta.setTextFormat(Qt.PlainText)
        meta.setText(detail)
        layout.addWidget(meta)
        self.viewer = QPlainTextEdit()
        self.viewer.setObjectName("NovelMaterial")
        self.viewer.setAccessibleName("完整提示词")
        self.viewer.setReadOnly(True)
        self.viewer.setPlainText(display_messages(messages) if text is None else text)
        layout.addWidget(self.viewer, 1)
        buttons = QDialogButtonBox()
        buttons.addButton("关闭", QDialogButtonBox.RejectRole)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
