"""单阶段可编辑材料和只读请求预览。"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.generation.novel import Message
from core.generation.writing import display_messages
from core.gui.widgets import body_label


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
        layout.addWidget(self.editor, 1)

    def selection(self) -> str:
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
