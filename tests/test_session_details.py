"""Wrapper details are shared by every model started in a box."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication

from monitor_maid.db import Database
from monitor_maid.ui.agent_dialog import AgentResumeDialog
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


def _pick_ollama(window, lane: int) -> None:
    combo = window.composer.lanes[lane].model
    for index in range(combo.count()):
        if str(combo.itemData(index)).startswith("ollama:"):
            combo.setCurrentIndex(index)
            return
    raise AssertionError("no Ollama model in the box")


def test_details_show_one_folder_for_every_started_model(tmp_path, qapp):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    window.show()
    qapp.processEvents()
    assert "No wrapper session is open" in window.session_details.body.toPlainText()
    assert not window.session_details.folder_button.isEnabled()

    folder = str(tmp_path)
    window.orchestrator.new_session(cwd=folder, title="Alpha")
    qapp.processEvents()
    text = window.session_details.body.toPlainText()
    assert "Alpha" in text
    assert folder in text
    assert "Every model in this session uses this folder." in text
    assert "No model is started yet" in text

    _pick_ollama(window, 0)
    window._start_lane(0)
    window.composer.add_button.click()
    qapp.processEvents()
    _pick_ollama(window, 1)
    window._start_lane(1)
    qapp.processEvents()
    text = window.session_details.body.toPlainText()
    assert "Box 1 ·" in text
    assert "Box 2 ·" in text
    assert text.count(folder) == 1
    assert window.orchestrator.current().cwd == folder

    window.details_button.click()
    qapp.processEvents()
    assert window.side_tabs.currentWidget() is window.session_details
    _close(window, qapp)
    db.close()


def test_resume_keeps_the_wrapper_folder(qapp, tmp_path):
    dialog = AgentResumeDialog(
        title="Resume Grok",
        directory=str(tmp_path),
        loader=lambda _directory: [],
        folder_locked=True,
    )
    qapp.processEvents()
    assert dialog.directory.isReadOnly()
    assert dialog.directory.text() == str(tmp_path)
    dialog.close()
