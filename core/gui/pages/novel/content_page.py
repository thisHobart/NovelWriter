"""单阶段可编辑材料和只读请求预览。"""
from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QTextBlockFormat, QTextCursor, QTextDocument, QTextOption
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QSpinBox,
    QTabWidget,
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

    def loadResource(self, resource_type, url):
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
        self.editor.setObjectName("NovelProse" if self.chapter is not None else "NovelMaterial")
        self.editor.setAccessibleName(title)
        self.editor.setTabChangesFocus(True)
        self.editor.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.editor.setPlaceholderText({
            "world": "写下时代、地点和影响故事的规则，或根据作品参数生成世界设定。",
            "characters": "写下人物的身份、目标和关系，或根据作品参数和世界设定生成人物资料。",
            "structure": "写下故事主线、转折和结局，或根据已有设定和人物生成整体结构。",
            "scenes": "可先写全书说明，再用「第 1 章 标题」分章写大纲和场景。\n也可以依据已有材料生成全书的场景规划。",
            "chapters": "在这里写本章正文，或根据场景规划和已保存的前文生成这一章。",
        }[stage])
        self.tabs = None
        if self.chapter is not None:
            layout.addWidget(self.editor, 1)
        else:
            self.tabs = QTabWidget()
            self.preview = MaterialPreview(title)
            self.tabs.addTab(self.preview, "Markdown 预览")
            self.tabs.addTab(self.editor, "编辑原文")
            self.tabs.setCurrentWidget(self.editor)
            self.tabs.setTabEnabled(0, False)
            self.tabs.currentChanged.connect(self._update_preview)
            self.editor.textChanged.connect(self._source_changed)
            layout.addWidget(self.tabs, 1)

    def set_content(self, text: str) -> None:
        """打开或生成材料时显示预览。空白页和正文直接编辑。"""
        self.editor.setPlainText(text)
        if self.tabs is not None and text.strip():
            self.tabs.setCurrentWidget(self.preview)

    def _source_changed(self) -> None:
        empty = self.editor.document().isEmpty()
        self.tabs.setTabEnabled(0, not empty)
        if empty:
            self.preview.clear()
        else:
            self._update_preview()

    def _update_preview(self) -> None:
        if self.tabs.currentWidget() is self.preview:
            self.preview.render_source(self.editor.toPlainText())

    def selection(self) -> str:
        if self.tabs is not None and self.tabs.currentWidget() is self.preview:
            # 片段转换会展开表格单元格，Qt 还会在列表项前添加一个额外换行。
            return self.preview.textCursor().selection().toPlainText().strip("\n")
        return self.editor.textCursor().selectedText().replace("\u2029", "\n")


class PromptDialog(QDialog):
    def __init__(self, title: str, detail: str, messages: tuple[Message, ...], parent: QWidget):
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
        self.viewer.setPlainText(display_messages(messages))
        layout.addWidget(self.viewer, 1)
        buttons = QDialogButtonBox()
        buttons.addButton("关闭", QDialogButtonBox.RejectRole)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
