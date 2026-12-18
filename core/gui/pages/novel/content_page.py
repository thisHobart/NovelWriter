"""直接显示 Markdown 材料，按章编辑纯文本正文。"""
from __future__ import annotations

import re

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QImage, QTextBlockFormat, QTextCursor, QTextDocument, QTextOption
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.generation.novel import Message
from core.generation.writing import display_messages
from core.gui import theme
from core.gui.widgets import body_label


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


class ContentPage(QWidget):
    def __init__(self, stage: str, title: str) -> None:
        super().__init__()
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
            self.chapter.setFixedWidth(146)
            line.addWidget(self.chapter)
            hint = QLabel("手动选择要读取或撰写的章号")
            hint.setObjectName("Secondary")
            line.addWidget(hint, 1)
            layout.addLayout(line)
            self.editor = QPlainTextEdit()
            self.editor.setObjectName("NovelProse")
            self.editor.setAccessibleName(title)
            self.editor.setTabChangesFocus(True)
            self.editor.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
            self.editor.setPlaceholderText("在这里写本章正文，或根据场景规划和已保存的前文生成这一章。")
        else:
            self.editor = MaterialPreview(title)
            self.editor.setPlaceholderText(f"点击「生成」创建{title}。")
        layout.addWidget(self.editor, 1)

    def selection(self) -> str:
        if self.chapter is None:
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
