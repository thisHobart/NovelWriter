"""小说原文行号。独立于文档绘制，不占用文字位置或撤销记录。"""
from __future__ import annotations

import re
from bisect import bisect_right
from html import unescape

from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QTextCursor, QTextDocument, QTextFormat
from PySide6.QtWidgets import QPlainTextEdit, QTextEdit, QWidget

from core.gui import theme


def _key(text: str) -> str:
    """对齐 Markdown 标题、列表、内联样式、链接和表格各列的可见文字。"""
    if re.fullmatch(r"\s*([-*_])(?:\s*\1){2,}\s*", text):
        return "---"
    text = re.sub(r"^\s*(?:>\s*)*(?:(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?)?", "", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]+\)", r"\1", text)
    return re.sub(r"[\s*_`#|~\\]", "", unescape(text))


def _preview_lines(document: QTextDocument, source: str) -> dict[int, int]:
    """按原文顺序匹配预览段落。空行和排版标记可能被折叠，无法对齐时不猜行号。"""
    candidates: dict[str, list[int]] = {}
    for number, line in enumerate(source.splitlines(), 1):
        if line.strip().startswith(("```", "~~~")):
            continue
        candidates.setdefault(_key(line), []).append(number)

    result = {}
    previous = 0
    block = document.begin()
    while block.isValid():
        index = block.blockNumber()
        text = block.text()
        cursor = QTextCursor(block)
        table = cursor.currentTable()
        if table:
            # 一行表格会被 Qt 拆成多个并排的文本块，只在首列旁标一次。
            row = table.cellAt(cursor).row()
            last = table.cellAt(row, table.columns() - 1).lastCursorPosition().blockNumber()
            while block.blockNumber() < last:
                block = block.next()
                text += "|" + block.text()
        elif block.blockFormat().hasProperty(QTextFormat.BlockTrailingHorizontalRulerWidth):
            text = "---"
        elif not text and not block.blockFormat().nonBreakableLines():
            block = block.next()
            continue
        matches = candidates.get(_key(text), ())
        offset = bisect_right(matches, previous)
        if offset < len(matches):
            previous = result[index] = matches[offset]
        block = block.next()
    return result


class LineNumbers(QWidget):
    """在视口左侧为可见的逻辑行绘制行号。文字自动折行不增加行号。"""

    def __init__(self, editor: QPlainTextEdit | QTextEdit) -> None:
        super().__init__(editor)
        self.editor = editor
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.hide()
        self._source = ""
        self._numbers: dict[int, int] | None = None
        self._count = 1
        editor.viewport().installEventFilter(self)
        if isinstance(editor, QPlainTextEdit):
            # 加载作品和切换章节时，工作区会暂时屏蔽编辑器信号。
            editor.document().blockCountChanged.connect(self._set_count)
            editor.cursorPositionChanged.connect(self.update)

    def set_source(self, source: str) -> None:
        """仅 Markdown 预览需要原稿。用户开启行号且看到预览时才建立对照。"""
        self._source = source
        self._numbers = None
        self._set_count(source.count("\n") + 1)

    def _set_count(self, count: int) -> None:
        self._count = count
        if not self.isHidden():
            self._layout()
            self.update()

    def show_numbers(self, enabled: bool) -> None:
        self.setVisible(enabled)
        self._layout()

    def _layout(self) -> None:
        digits = max(2, len(str(self._count)))
        width = digits * self.fontMetrics().horizontalAdvance("0") + 3 * theme.SP[2]
        margin = 0 if self.isHidden() else width
        if self.editor.viewportMargins().left() != margin:
            self.editor.setViewportMargins(margin, 0, 0, 0)
        view = self.editor.viewport().geometry()
        self.setGeometry(view.left() - width, view.top(), width, view.height())

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if not self.isHidden():
            if event.type() in (QEvent.Resize, QEvent.Move, QEvent.Show):
                self._layout()
            elif event.type() == QEvent.Paint:
                self.update()
        return False

    def paintEvent(self, event: QPaintEvent) -> None:
        editor = self.editor
        plain = isinstance(editor, QPlainTextEdit)
        if not plain and self._numbers is None:
            self._numbers = _preview_lines(editor.document(), self._source)
        current = editor.textCursor().blockNumber() if plain else -1
        block = editor.firstVisibleBlock() if plain else editor.cursorForPosition(QPoint(0, 0)).block()
        gap = theme.SP[2]
        edge = self.width() - gap
        with QPainter(self) as painter:
            painter.fillRect(0, 0, edge, self.height(), QColor(theme.SURFACE))
            painter.setPen(QColor(theme.LINE))
            painter.drawLine(edge, 0, edge, self.height())
            while block.isValid():
                rect = editor.cursorRect(QTextCursor(block))
                if rect.top() >= self.height():
                    break
                index = block.blockNumber()
                number = index + 1 if plain else self._numbers.get(index)
                if number and rect.bottom() >= 0:
                    painter.setPen(QColor(theme.ACCENT if index == current else theme.INK_600))
                    painter.drawText(0, rect.top(), edge - gap, rect.height(),
                                     Qt.AlignRight | Qt.AlignVCenter, str(number))
                block = block.next()
