"""Offscreen startup: an empty session closes without calling a model."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication

from monitor_maid.db import Database
from monitor_maid.ui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def test_empty_session_shuts_down_cleanly(tmp_path, qapp):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    window.show()
    qapp.processEvents()
    assert window.session_combo.count() == 0
    assert window.orchestrator.current() is None
    assert not hasattr(window, "monitor_button")
    assert not hasattr(window, "new_grok_button")
    menus = [action.text().replace("&", "") for action in window.menuBar().actions()]
    assert "Grok" not in menus
    assert "Session" in menus
    assert len(window.composer.lanes) == 1
    assert window.composer.add_button.text() == "+"
    assert window.composer.add_button.isVisible()
    actions = [action.text() for action in window.composer.lanes[0].session_menu.actions()]
    assert actions[:3] == ["Start session", "Resume session", "End session"]
    assert "Session details" in actions
    assert not window.composer.lanes[0].close_button.isVisible()
    labels = [
        window.composer.lanes[0].model.itemText(index)
        for index in range(window.composer.lanes[0].model.count())
    ]
    assert any(label.startswith("Grok") for label in labels)
    assert any(label.startswith("Claude") for label in labels)
    assert not hasattr(window.history, "verify")
    assert not hasattr(window.history, "interact")
    assert window.composer.local_edit.objectName() == "localInput"
    window.orchestrator.new_session()
    qapp.processEvents()
    assert window.session_combo.count() == 1
    assert window.orchestrator.current() is not None
    assert window.orchestrator.current().execution_mode == "manual"
    assert window.orchestrator.current().grok_relay_limit == 4
    assert len(window.composer.lanes) == 1
    window.close()
    for _ in range(30):
        qapp.processEvents()
        if window._quit_done and not window.isVisible():
            break
    assert window._quit_done
    assert db.get_setting("app_running") == "0"
    # A session with no turns is removed instead of storing an empty summary.
    assert db.list_sessions() == []
    db.close()


def test_chat_is_on_the_left_and_history_and_input_are_on_the_right(tmp_path, qapp):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    window.resize(1240, 800)
    window.show()
    qapp.processEvents()
    window.orchestrator.new_session()
    qapp.processEvents()

    def left_edge(widget) -> int:
        return widget.mapTo(window, widget.rect().topLeft()).x()

    def top_edge(widget) -> int:
        return widget.mapTo(window, widget.rect().topLeft()).y()

    assert left_edge(window.transcript) < left_edge(window.history)
    assert abs(left_edge(window.composer) - left_edge(window.history)) < 40
    assert top_edge(window.composer) > top_edge(window.history)
    assert window.composer.width() < window.width() * 0.7
    lane = window.composer.lanes[0]
    assert top_edge(lane.model) < top_edge(lane.edit)
    assert top_edge(lane.session_button) < top_edge(lane.edit)
    assert left_edge(window.composer.add_button) > left_edge(lane.edit)
    assert top_edge(window.composer.enter_sends) > top_edge(lane.edit)
    window.composer.add_button.click()
    qapp.processEvents()
    assert len(window.composer.lanes) == 2
    second = window.composer.lanes[1]
    assert left_edge(second.edit) > left_edge(lane.edit)
    assert abs(top_edge(lane.edit) - top_edge(second.edit)) <= 2
    window.close()
    for _ in range(30):
        qapp.processEvents()
        if window._quit_done and not window.isVisible():
            break
    db.close()
