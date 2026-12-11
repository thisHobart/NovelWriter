"""Readers for the latest generation result inside the novel workspace."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QTabWidget, QTextBrowser, QVBoxLayout, QWidget

from core.gui import theme


def version_tabs(current, generated):
    tabs = QTabWidget()
    tabs.setDocumentMode(True)
    tabs.addTab(current, "当前内容")
    tabs.addTab(generated, "AI 生成稿")
    return tabs


def fill_draft(layout, draft):
    if draft.error:
        error = QLabel(draft.error)
        error.setTextFormat(Qt.PlainText)
        error.setTextInteractionFlags(Qt.TextSelectableByMouse)
        error.setWordWrap(True)
        error.setStyleSheet(f"background: #FAF2E4; color: {theme.INK_600}; padding: 8px; border-radius: 4px;")
        layout.addWidget(error)
    if draft.text.strip():
        content = QTextBrowser()
        content.setPlainText(draft.text)
        content.setMinimumHeight(220)
        layout.addWidget(content, 1)
    elif not draft.error:
        layout.addWidget(QLabel("模型没有返回内容"))


def draft_panel():
    panel = QWidget()
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(12, 12, 12, 12)
    return panel, layout
