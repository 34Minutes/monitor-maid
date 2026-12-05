"""The wrapper session name is shared by every input box."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication

from monitor_maid.db import Database
from monitor_maid.ui.agent_dialog import WrapperSessionDialog
from monitor_maid.ui.main_window import MainWindow


@pytest.fixture
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def _close(window, qapp) -> None:
    window.close()
    for _ in range(30):
        qapp.processEvents()
        if window._quit_done and not window.isVisible():
            break


def test_a_name_typed_on_a_box_is_the_wrapper_name(tmp_path, qapp):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    window.show()
    qapp.processEvents()

    window.composer.lanes[0].name_edit.setText("Early")
    qapp.processEvents()
    assert window.windowTitle().endswith("Early")
    assert window.session_combo.currentText() == "Early"
    assert window.session_combo.currentData() == "__pending__"

    window.orchestrator.new_session(title="Early")
    qapp.processEvents()
    assert window.orchestrator.current().title == "Early"
    assert window.composer.lanes[0].name_edit.text() == "Early"
    assert window.session_combo.currentText().startswith("Early")
    assert window.session_combo.currentData() != "__pending__"

    window.composer.lanes[0].name_edit.setText("Shared")
    qapp.processEvents()
    assert window.orchestrator.current().title == "Shared"
    assert window.session_combo.currentText().startswith("Shared")
    assert window.windowTitle().endswith("Shared")
    assert window.status_label.text() != "Session renamed."

    window.composer.add_button.click()
    qapp.processEvents()
    assert window.composer.lanes[1].name_edit.text() == "Shared"
    window.composer.lanes[1].name_edit.setText("Both")
    qapp.processEvents()
    assert window.composer.lanes[0].name_edit.text() == "Both"
    assert window.composer.lanes[1].name_edit.text() == "Both"
    assert window.orchestrator.current().title == "Both"

    dialog = WrapperSessionDialog(str(tmp_path), name=window.composer.session_name())
    assert dialog.name.text() == "Both"
    dialog.close()
    _close(window, qapp)
    db.close()
