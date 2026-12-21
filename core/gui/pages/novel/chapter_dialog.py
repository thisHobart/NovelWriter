"""在作者确认前展示章号对照、关联材料和需要人工核对的内容。"""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.generation.chapter_management import ChapterChange, chapter_titles, preview_change
from core.generation.novel import Novel
from core.generation.writing import chapter_plan_ranges
from core.gui import theme
from core.gui.widgets import danger_button, primary_button, secondary_button


def _label(text: str, style: str) -> QLabel:
    label = QLabel()
    label.setTextFormat(Qt.PlainText)
    label.setObjectName(style)
    label.setWordWrap(True)
    label.setText(text)
    return label


class ChapterDialog(QDialog):
    """只生成变更预览。关闭或取消时不改变正文、规划或讨论。"""

    def __init__(self, book: Novel, current: int, catalog: list[tuple[int, tuple[str, bool]]],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.book = book
        self.change: ChapterChange | None = None
        self._titles = {number: title for number, (title, _) in catalog}
        self._plans = chapter_titles(book.texts["scenes"])
        self.setWindowTitle("管理章节")
        self.setObjectName("NovelChapterDialog")
        self.resize(730, 590)
        self.setMinimumSize(570, 480)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        actions = QHBoxLayout()
        self.modes = QButtonGroup(self)
        self.insert = self._mode("插入章节", actions)
        self.move = self._mode("移动章节", actions)
        self.delete = self._mode("删除章节", actions)
        self.insert.setChecked(True)
        self.move.setEnabled(len(catalog) > 1)
        actions.addStretch()
        actions.addWidget(_label(f"当前共 {len(catalog)} 章", "Secondary"))
        layout.addLayout(actions)

        settings = QHBoxLayout()
        self.subject = QLabel("参照章节")
        self.chapter = QComboBox()
        self.chapter.setAccessibleName("选择章节")
        self.chapter.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        for number, title in self._titles.items():
            self.chapter.addItem(f"第 {number} 章  {title}".rstrip(), number)
        self.chapter.setCurrentIndex(max(0, self.chapter.findData(current)))
        self.destination = QLabel()
        self.target = QComboBox()
        self.target.setAccessibleName("调整后的位置")
        self.target.setMinimumWidth(150)
        settings.addWidget(self.subject)
        settings.addWidget(self.chapter, 1)
        settings.addWidget(self.destination)
        settings.addWidget(self.target)
        layout.addLayout(settings)
        self.summary = _label("", "CardTitle")
        layout.addWidget(self.summary)

        self.table = QTableWidget(0, 5)
        self.table.setObjectName("ChapterChanges")
        self.table.setAccessibleName("章节调整前后对照")
        self.table.setHorizontalHeaderLabels(["原章号", "调整后", "章节标题", "正文", "场景规划"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(32)
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        # 整表填充完再测量一遍，避免长篇每写一个单元格就重算所有行的列宽。
        header.setSectionResizeMode(QHeaderView.Fixed)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        layout.addWidget(self.table, 3)
        previews = QHBoxLayout()
        self.body_title, self.detail = self._preview("原正文", previews)
        self.plan_title, self.plan_detail = self._preview("原场景规划", previews)
        layout.addLayout(previews, 2)
        self.note = _label("", "Secondary")
        layout.addWidget(self.note)

        footer = QHBoxLayout()
        footer.addWidget(_label("确认后可继续编辑，保存作品时写入文件。", "Secondary"), 1)
        self.cancel = secondary_button("取消")
        self.confirm = primary_button("确认插入")
        self.remove = danger_button("确认删除")
        for button in (self.cancel, self.confirm, self.remove):
            button.setAutoDefault(False)
            footer.addWidget(button)
        self.cancel.clicked.connect(self.reject)
        self.confirm.clicked.connect(self.accept)
        self.remove.clicked.connect(self.accept)
        layout.addLayout(footer)
        self.modes.buttonClicked.connect(self._configure)
        self.chapter.currentIndexChanged.connect(self._configure)
        self.target.currentIndexChanged.connect(self._refresh)
        self.table.currentCellChanged.connect(self._show_detail)
        self._configure()

    @staticmethod
    def _preview(name: str, panels: QHBoxLayout) -> tuple[QLabel, QPlainTextEdit]:
        column = QVBoxLayout()
        column.setSpacing(6)
        title = _label(name, "Secondary")
        viewer = QPlainTextEdit()
        viewer.setObjectName("ChapterDetail")
        viewer.setReadOnly(True)
        viewer.setAccessibleName(name)
        viewer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        viewer.setMinimumHeight(84)
        column.addWidget(title)
        column.addWidget(viewer, 1)
        panels.addLayout(column, 1)
        return title, viewer

    def _mode(self, text: str, row: QHBoxLayout) -> QPushButton:
        button = secondary_button(text)
        button.setObjectName("NovelMode")
        button.setCheckable(True)
        button.setAutoDefault(False)
        self.modes.addButton(button)
        row.addWidget(button)
        return button

    def _configure(self) -> None:
        number = self.chapter.currentData()
        insert, delete = self.insert.isChecked(), self.delete.isChecked()
        self.subject.setText("参照章节" if insert else "删除章节" if delete else "移动章节")
        self.destination.setVisible(not delete)
        self.destination.setText("插入位置" if insert else "移动到")
        self.target.setVisible(not delete)
        self.confirm.setVisible(not delete)
        self.confirm.setText("确认插入" if insert else "确认移动")
        self.remove.setVisible(delete)
        self.remove.setText(f"确认删除第 {number} 章")
        with QSignalBlocker(self.target):
            self.target.clear()
            if insert:
                self.target.addItem("在本章之后", number + 1)
                self.target.addItem("在本章之前", number)
            elif not delete:
                for other in self._titles:
                    if other != number:
                        self.target.addItem(f"第 {other} 章", other)
                self.target.setCurrentIndex(min(self.chapter.currentIndex(), self.target.count() - 1))
        self._refresh()

    def _refresh(self) -> None:
        number, target = self.chapter.currentData(), self.target.currentData()
        if self.insert.isChecked():
            change = preview_change(self.book, "insert", target)
            summary = f"新增第 {target} 章"
        elif self.move.isChecked():
            change = preview_change(self.book, "move", number, target)
            summary = f"第 {number} 章移到第 {target} 章"
        else:
            change = preview_change(self.book, "delete", number)
            summary = f"删除第 {number} 章" + ("及其对应规划" if number in self._plans else "")
        self.change = change
        rows = [(old, new) for old, new in change.mapping.items() if old != new]
        shifted = sum(new is not None for _, new in rows)
        if change.added is not None:
            rows.insert(0, (None, change.added))
        self.summary.setText(summary + (f"  ·  {shifted} 章将重新编号" if shifted else ""))
        warning = change.review or "只调整可识别的章标题和规划。正文中的跨章提及请自行核对。"
        if self.delete.isChecked():
            warning = "删除后历史引用将标为已删除。" + warning
            if len(self._titles) == 1:
                warning = "删除最后一章后会保留空白的第 1 章入口。" + (change.review or "")
        self.note.setText(warning)
        self._rows = rows
        with QSignalBlocker(self.table):
            self.table.clearContents()
            self.table.setRowCount(len(rows))
            selected = 0
            for row, (old, new) in enumerate(rows):
                if change.added is None and old == number:
                    selected = row
                body = self.book.chapters.get(old, "")
                plan = "已关联" if old in self._plans else "未规划"
                if change.review and not self._plans:
                    plan = "待核对"
                values = ["新增" if old is None else f"第 {old} 章",
                          "删除" if new is None else f"第 {new} 章",
                          self._titles.get(old, "") or "—",
                          f"{len(body):,} 字符" if body.strip() else "空白", plan]
                for col, value in enumerate(values):
                    cell = QTableWidgetItem(value)
                    cell.setToolTip(value)
                    if col == 1:
                        cell.setForeground(QColor(theme.DANGER if new is None else theme.ACCENT))
                    self.table.setItem(row, col, cell)
            for col in (0, 1, 3, 4):
                self.table.resizeColumnToContents(col)
            self.table.setCurrentCell(selected, 0)
            self.table.scrollToItem(self.table.item(selected, 0))
        self._show_detail()

    def _show_detail(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        old, new = self._rows[row]
        if old is None:
            tag = f"新增第 {new} 章"
        elif new is None:
            tag = f"待删除第 {old} 章"
        else:
            tag = f"原第 {old} 章"
        self.body_title.setText(tag + " · 正文")
        body = self.book.chapters.get(old, "")
        heading = tag + " · 场景规划"
        if old in self._plans:
            raw = self.book.texts["scenes"]
            plan = "".join(raw[start:end] for start, end in chapter_plan_ranges(raw, old, include_shared=False))
        elif not self._plans:
            plan = self.book.texts["scenes"]
            if plan.strip():
                heading = "自由格式规划 · 保留原文，请核对"
        else:
            plan = ""
        self.plan_title.setText(heading)
        self.detail.setPlainText(body or "空白章")
        self.plan_detail.setPlainText(plan or "尚无对应规划")
