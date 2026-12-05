"""Choosing a model in a box's menu changes that box's model."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication

from monitor_maid.db import Database
from monitor_maid.ui.main_window import MainWindow


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def test_picking_another_local_model_changes_the_box(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr(MainWindow, "_consider_model_switch", lambda self, model: None)
    # The real model list would replace the names this test sets, whenever it arrives.
    monkeypatch.setattr(MainWindow, "_refresh_model_list", lambda self: None)
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    window.show()
    qapp.processEvents()
    window._model_names = ["hermes:latest", "arete:latest"]
    window._fill_model_combo("hermes:latest")
    orch = window.orchestrator
    orch.new_session("hermes:latest", cwd=str(tmp_path))
    qapp.processEvents()
    window._start_lane(0)
    lane = window.composer.lanes[0]
    assert lane.model_key() == "ollama:hermes:latest"

    lane.model.setCurrentIndex(lane.model.findData("ollama:arete:latest"))
    qapp.processEvents()

    assert lane.model_key() == "ollama:arete:latest"
    assert lane.binding.model_key == "ollama:arete:latest"
    assert orch.agent("local").model == "arete:latest"
    for session in db.list_sessions():
        db.mark_closed(session.id)
    window.close()
    db.close()


def test_a_restored_model_missing_from_the_menu_is_shown_once_it_arrives(qapp):
    from monitor_maid.registry import build_registry
    from monitor_maid.ui.composer import Composer

    composer = Composer()
    composer.set_models(build_registry(["hermes:latest"], []))
    composer.show_model(0, "grok:grok-4.7")
    lane = composer.lanes[0]
    assert lane.model_key() == "grok:"  # the plain Grok entry stands in for now
    composer.set_models(build_registry(["hermes:latest"], ["grok-4.7", "grok-mini"]))
    assert lane.model_key() == "grok:grok-4.7"
    assert lane.wanted_key == ""
    # After that, the person's choice is what stays.
    lane.model.setCurrentIndex(lane.model.findData("grok:grok-mini"))
    composer.set_models(build_registry(["hermes:latest"], ["grok-4.7", "grok-mini"]))
    assert lane.model_key() == "grok:grok-mini"
