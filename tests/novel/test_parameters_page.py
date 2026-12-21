"""Parameter dropdown actions must respect the disabled generation state."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.gui.pages.novel.parameters_page import ParametersPage  # noqa: E402


def test_disabled_parameter_combo_arrow_does_not_open_popup() -> None:
    app = QApplication.instance() or QApplication([])
    page = ParametersPage()
    page.show()
    combo = page.combos["genre"]
    arrow = combo.lineEdit().actions()[-1]

    combo.showPopup()
    app.processEvents()
    assert combo.view().isVisible()
    combo.hidePopup()

    page.setEnabled(False)
    app.processEvents()
    assert not combo.view().isVisible()
    combo.showPopup()
    arrow.trigger()
    app.processEvents()
    assert not combo.view().isVisible()

    page.setEnabled(True)
    arrow.trigger()
    app.processEvents()
    assert combo.view().isVisible()
    combo.hidePopup()
    page.deleteLater()
