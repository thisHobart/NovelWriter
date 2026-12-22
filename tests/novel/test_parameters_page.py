"""第 1 阶段只保留标题、篇幅和构想编辑区。"""
import os
import pytest

from core.generation.novel import PARAMETERS  # noqa: E402

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.gui.pages.novel.parameters_page import ParametersPage  # noqa: E402


def test_parameters_page_uses_compact_fields_and_markdown_editor() -> None:
    app = QApplication.instance() or QApplication([])
    page = ParametersPage()
    page.show()
    assert not hasattr(page, "combos")
    assert page.title_edit.accessibleName() == "作品标题"
    assert page.length_combo.accessibleName() == "故事篇幅"
    assert page.idea_edit.accessibleName().startswith(PARAMETERS["idea"])
    assert page.preview_button.isChecked()
    assert page.edit_button.text() == "编辑"
    page.idea_edit.setPlainText("手写稿")
    page.apply_generated_idea("## 核心定位与基调\n生成稿")
    page.idea_edit.undo()
    assert page.idea_edit.toPlainText() == "手写稿"
    app.processEvents()
    page.deleteLater()
