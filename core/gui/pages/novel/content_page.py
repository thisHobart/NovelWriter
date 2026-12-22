"""直接显示 Markdown 材料，按章编辑纯文本正文。"""
from __future__ import annotations

import re

from PySide6.QtCore import QMimeData, QSignalBlocker, Qt, QUrl, Signal
from PySide6.QtGui import (
    QFont,
    QImage,
    QPaintEvent,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextOption,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.generation.novel import DEFAULT_PROSE_STYLE, Message
from core.generation.writing import display_messages
from core.gui import icons, theme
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


class _ChapterSelector(QComboBox):
    """为窄窗口省略长标题，并在所有平台显示下拉箭头。"""

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        painter.drawComplexControl(QStyle.CC_ComboBox, option)
        area = self.rect().adjusted(10, 0, -26, 0)
        text = self.fontMetrics().elidedText(self.currentText(), Qt.ElideRight, area.width())
        painter.setPen(self.palette().text().color())
        painter.drawText(area, Qt.AlignVCenter | Qt.AlignLeft, text)
        arrow = icons.pixmap("chevron", theme.INK_600, 14)
        painter.drawPixmap(self.width() - 21, (self.height() - 14) // 2, arrow)


class ProseStyleDialog(QDialog):
    """正文文笔风格配置，独立于作品参数页。"""

    changed = Signal(str, bool)
    quote_requested = Signal(str)

    def __init__(self, style: str, enabled: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("正文文笔风格")
        self.resize(620, 520)
        layout = QVBoxLayout(self)
        self.enabled = QCheckBox("启用")
        self.enabled.setChecked(enabled)
        actions = QHBoxLayout()
        actions.addWidget(self.enabled)
        self.restore = secondary_button("恢复默认目标")
        actions.addWidget(self.restore)
        actions.addStretch()
        layout.addLayout(actions)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.style_edit = QPlainTextEdit()
        self.style_edit.setAccessibleName("正文文笔风格")
        self.style_edit.setPlainText(style)
        self.style_edit.setTabChangesFocus(True)
        layout.addWidget(self.style_edit, 1)
        bottom = QHBoxLayout()
        quote = secondary_button("引用选段")
        quote.clicked.connect(lambda: self.quote_requested.emit(self.style_edit.textCursor().selectedText()))
        bottom.addWidget(quote)
        bottom.addStretch()
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        bottom.addWidget(buttons)
        layout.addLayout(bottom)
        self.enabled.toggled.connect(self._sync)
        self.restore.clicked.connect(self._restore)
        self._sync()

    def _sync(self) -> None:
        self.style_edit.setEnabled(self.enabled.isChecked())
        self.restore.setEnabled(self.enabled.isChecked() and self.style_edit.toPlainText() != DEFAULT_PROSE_STYLE)
        self.status.setText("正文生成使用此文风，AI 讨论可按需查阅。" if self.enabled.isChecked()
                            else "已关闭，保存的文字会保留但不会用于正文生成。")

    def _restore(self) -> None:
        self.style_edit.selectAll()
        self.style_edit.insertPlainText(DEFAULT_PROSE_STYLE)
        self.style_edit.moveCursor(QTextCursor.Start)
        self._sync()

    def accept(self) -> None:
        self.changed.emit(self.style_edit.toPlainText(), self.enabled.isChecked())
        super().accept()


class ChapterNavigation(QWidget):
    valueChanged = Signal(int)
    create_requested = Signal(int)
    style_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._number = 1
        self.catalog = []
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        self.directory = secondary_button("章节目录", "list")
        self.directory.clicked.connect(self.show_directory)
        row.addWidget(self.directory)
        group = QHBoxLayout()
        group.setSpacing(0)
        self.previous = secondary_button("", "previous")
        self.next = secondary_button("", "next")
        self.selector = _ChapterSelector()
        self.selector.setObjectName("NovelChapter")
        self.selector.setAccessibleName("当前章节")
        self.selector.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.selector.setMinimumWidth(92)
        self.selector.setMaximumWidth(200)
        self.selector.activated.connect(self._select)
        for button, name, label in ((self.previous, "ChapterPrevious", "上一章"),
                                    (self.next, "ChapterNext", "下一章")):
            button.setObjectName(name)
            button.setAccessibleName(label)
            button.setToolTip(label)
            button.setFixedWidth(theme.CONTROL_HEIGHT + 2)
        self.previous.clicked.connect(lambda: self._select(self.selector.currentIndex() - 1))
        self.next.clicked.connect(lambda: self._select(self.selector.currentIndex() + 1))
        group.addWidget(self.previous)
        group.addWidget(self.selector, 1)
        group.addWidget(self.next)
        row.addLayout(group, 1)
        self.total = QLabel()
        self.total.setObjectName("Secondary")
        row.addWidget(self.total)
        row.addStretch()
        self.style_button = secondary_button("正文文笔风格")
        self.style_button.clicked.connect(self.style_requested.emit)
        row.addWidget(self.style_button)
        self.create = secondary_button("新建章节", "plus")
        self.create.clicked.connect(lambda: self.create_requested.emit(self.catalog[-1][0] + 1))
        row.addWidget(self.create)
        self.set_catalog([(1, "", False)])

    def value(self) -> int:
        return self._number

    def setValue(self, number: int) -> None:
        if number > 0 and number != self._number:
            self._number = number
            self.valueChanged.emit(number)

    def _select(self, index: int) -> None:
        if 0 <= index < len(self.catalog):
            self.setValue(self.catalog[index][0])

    def set_catalog(self, entries: list[tuple[int, str, bool]]) -> None:
        # 正文编辑也会刷新目录，只有条目变化时才重建下拉选项。
        normalized = sorted({number: (title.strip(), has_body) for number, title, has_body in entries}.items())
        if normalized != self.catalog:
            self.catalog = normalized
            self.selector.clear()
            for number, (title, _) in self.catalog:
                self.selector.addItem(f"第 {number} 章  {title}".rstrip(), number)
            self.total.setText(f"共 {len(self.catalog)} 章")
        index = self.selector.findData(self._number)
        self.selector.setCurrentIndex(index)
        self.selector.setToolTip(self.selector.currentText())
        self.previous.setEnabled(index > 0)
        self.next.setEnabled(0 <= index < len(self.catalog) - 1)

    def set_style_enabled(self, enabled: bool) -> None:
        self.style_button.setText("正文文笔风格" if enabled else "正文文笔风格（未启用）")

    def show_directory(self) -> None:
        menu = self._chapter_menu()
        menu.exec(self.directory.mapToGlobal(self.directory.rect().bottomLeft()))
        menu.deleteLater()

    def _chapter_menu(self) -> QMenu:
        menu = QMenu(self)
        for index, (number, (_, has_body)) in enumerate(self.catalog):
            label = self.selector.itemText(index).replace("&", "&&")
            action = menu.addAction(label + ("  ✓" if has_body else ""))
            action.setCheckable(True)
            action.setChecked(number == self.value())
            action.triggered.connect(lambda _checked=False, value=number: self.setValue(value))
        return menu


class ContentPage(QWidget):
    material_changed = Signal(str, str)

    def __init__(self, stage: str, title: str) -> None:
        super().__init__()
        self.stage = stage
        self.stream_preview: QPlainTextEdit | None = None
        self._stream_editing = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        self._incomplete = ""
        self.review_incomplete = secondary_button("查看未完成的回复")
        self.review_incomplete.hide()
        self.review_incomplete.clicked.connect(self._review_incomplete)
        layout.addWidget(self.review_incomplete, 0, Qt.AlignLeft)
        self.chapter = ChapterNavigation() if stage == "chapters" else None
        if self.chapter is not None:
            layout.setContentsMargins(24, 14, 24, 20)
            layout.addWidget(self.chapter)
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

    def set_incomplete(self, text: str) -> None:
        self._incomplete = text
        self.review_incomplete.setVisible(bool(text.strip()))

    def _review_incomplete(self) -> None:
        dialog = PromptDialog("未完成的回复", "以下内容未写入作品，重新生成前可复制需要的片段。",
                              (), self, text=self._incomplete)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def append_preview(self, text: str) -> None:
        """临时预览有独立文档，不触发编辑、目录更新、引用或保存。"""
        if self.stream_preview is None:
            self._stream_editing = self.edit_button.isChecked() if self.chapter is None else False
            preview = self.stream_preview = QPlainTextEdit()
            preview.setObjectName("NovelProse" if self.chapter is not None else "NovelMaterial")
            preview.setAccessibleName("生成中，临时预览")
            preview.setReadOnly(True)
            preview.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
            if self.chapter is None:
                self.preview_button.setEnabled(False)
                self.edit_button.setEnabled(False)
                self.views.hide()
            else:
                self.editor.hide()
            self.layout().addWidget(preview, 1)
        preview = self.stream_preview
        bar = preview.verticalScrollBar()
        bottom = bar.value() == bar.maximum()
        cursor = QTextCursor(preview.document())
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(text)
        if bottom:
            bar.setValue(bar.maximum())

    def clear_preview(self) -> None:
        if self.stream_preview is None:
            return
        self.stream_preview.hide()
        self.stream_preview.deleteLater()
        self.stream_preview = None
        if self.chapter is None:
            self.preview_button.setEnabled(True)
            self.edit_button.setEnabled(True)
            self.edit_button.setChecked(self._stream_editing)
            self.views.show()
        else:
            self.editor.show()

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
        if self.stream_preview is not None:
            return ""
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
