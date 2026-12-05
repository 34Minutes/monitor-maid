"""Each input box has its own model session. Name and folder stay on the wrapper."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication

from monitor_maid.db import Database
from monitor_maid.ui.main_window import MainWindow
from monitor_maid.ui.model_session_dialog import ModelSessionDialog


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
    raise AssertionError("no Ollama model")


def _sent_to_grok(window, job, text):
    """The job sends text to the box's grok agent, which runs grok-test."""
    assert job.kind == "send"
    assert [(step.handle, step.text) for step in job.steps] == [("grok", text)]
    agent = window.orchestrator.agent("grok")
    assert agent is not None
    assert agent.backend == "grok"
    assert agent.model == "grok-test"
    return agent


def test_extra_boxes_close_and_end_their_model_session(tmp_path, qapp):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    window.show()
    qapp.processEvents()
    window.orchestrator.new_session(cwd=str(tmp_path), title="Alpha")
    qapp.processEvents()
    assert not window.composer.lanes[0].close_button.isVisible()
    actions = [action.text() for action in window.composer.lanes[0].session_menu.actions()]
    assert "Session details" in actions

    window.composer.add_button.click()
    window.composer.add_button.click()
    qapp.processEvents()
    assert len(window.composer.lanes) == 3
    assert window.composer.lanes[1].close_button.isVisible()
    assert window.composer.lanes[2].close_button.isVisible()
    _pick_ollama(window, 1)
    window._start_lane(1)
    assert window.composer.lanes[1].binding.started
    window.composer.lanes[1].close_button.click()
    qapp.processEvents()
    assert len(window.composer.lanes) == 2
    assert window.composer.lanes[0].edit.objectName() == "localInput"
    assert window.composer.lanes[1].edit.objectName() == "laneInput1"
    assert window.composer.lanes[1].close_button.isVisible()
    assert not window.composer.lanes[1].binding.started
    assert window.composer.add_button.isVisible()
    assert window.orchestrator.current().title == "Alpha"
    assert window.orchestrator.current().cwd == str(tmp_path)
    _close(window, qapp)
    db.close()


def test_session_details_on_a_box_edit_the_shared_name_and_that_model(tmp_path, qapp):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    window.show()
    qapp.processEvents()
    window.orchestrator.new_session(cwd=str(tmp_path), title="Alpha")
    qapp.processEvents()
    window.composer.add_button.click()
    qapp.processEvents()
    lane = window.composer.lanes[1]
    other = next(
        str(lane.model.itemData(index))
        for index in range(lane.model.count())
        if str(lane.model.itemData(index)) != lane.model_key()
    )
    window._apply_model_session_details(
        1,
        name="Shared",
        folder=str(tmp_path),
        model_key=other,
    )
    qapp.processEvents()
    assert window.orchestrator.current().title == "Shared"
    assert window.orchestrator.current().cwd == str(tmp_path)
    assert window.composer.lanes[0].name_edit.text() == "Shared"
    assert window.composer.lanes[1].name_edit.text() == "Shared"
    assert window.composer.lanes[1].model_key() == other
    dialog = ModelSessionDialog(
        box=2,
        name="Shared",
        folder=str(tmp_path),
        models=list(window._registry),
        model_key=other,
        status="started",
    )
    assert dialog.name.text() == "Shared"
    assert dialog.folder.text() == str(tmp_path)
    assert dialog.model.currentData() == other
    dialog.close()
    _close(window, qapp)
    db.close()


def _quiet_model_list(window) -> None:
    """Ignore the model list the window asked for while it was opening."""
    window._model_list_gen = 10**9
    window._refresh_model_list = lambda: None


def _use_models(window, *, ollama: list[str], grok: list[str]) -> None:
    window._model_names = list(ollama)
    window._grok_model_names = list(grok)
    window._fill_model_combo()


def _pick(window, lane: int, prefix: str) -> str:
    combo = window.composer.lanes[lane].model
    for index in range(combo.count()):
        key = str(combo.itemData(index) or "")
        if key.startswith(prefix):
            combo.setCurrentIndex(index)
            return key
    raise AssertionError(f"no {prefix} model on box {lane + 1}")


def test_second_box_keeps_a_model_picked_while_its_menu_is_open(tmp_path, qapp):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    _quiet_model_list(window)
    window.show()
    qapp.processEvents()
    window.orchestrator.new_session(cwd=str(tmp_path), title="Alpha")
    qapp.processEvents()
    window.composer.add_button.click()
    qapp.processEvents()
    _use_models(window, ollama=["llama3.2:latest"], grok=[])
    lane0 = window.composer.lanes[0].model_key()
    lane1 = window.composer.lanes[1]
    assert lane0.startswith("ollama:")
    assert lane1.model_key().startswith("ollama:")

    # Opening the menu refreshes the model list. The click must survive that.
    window._model_popup_combo = lane1.model
    window._on_models_listed(
        window._model_list_gen,
        "OK\nOLLAMA\tllama3.2:latest\nGROK\tgrok-4",
    )
    qapp.processEvents()
    assert window._model_names_pending
    assert lane1.model_key().startswith("ollama:")
    chosen = _pick(window, 1, "grok:")
    assert chosen == "grok:"
    lane1.model.hidePopup()
    qapp.processEvents()

    assert window.composer.lanes[1].model_key() == "grok:grok-4"
    assert window.composer.model_at(1).backend == "grok"
    assert window.composer.lanes[0].model_key() == lane0
    assert window.orchestrator.current().title == "Alpha"
    assert window.orchestrator.current().cwd == str(tmp_path)
    _close(window, qapp)
    db.close()


def test_second_box_enter_sends_its_text_to_grok(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr("monitor_maid.ui.main_window.grok_available", lambda: True)
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    _quiet_model_list(window)
    window.show()
    qapp.processEvents()
    window.orchestrator.new_session(cwd=str(tmp_path), title="Alpha")
    qapp.processEvents()
    window.composer.add_button.click()
    qapp.processEvents()
    _use_models(window, ollama=["llama3.2:latest"], grok=["grok-test"])
    lane0 = window.composer.lanes[0].model_key()
    _pick(window, 1, "grok:")
    window.orchestrator._pump = lambda: None
    edit = window.composer.lanes[1].edit
    edit.setPlainText("hello from box 2")
    edit.send.emit()
    qapp.processEvents()

    assert edit.toPlainText() == ""
    assert len(window.orchestrator.queue) == 1
    job = window.orchestrator.queue[0]
    agent = _sent_to_grok(window, job, "hello from box 2")
    assert agent.pending_id
    assert window.composer.lanes[1].binding.handle == "grok"
    assert window.composer.lanes[1].binding.started
    assert window.composer.lanes[1].binding.model_key == "grok:grok-test"
    assert window.composer.lanes[0].model_key() == lane0
    assert window.orchestrator.current().title == "Alpha"
    assert window.orchestrator.current().cwd == str(tmp_path)
    _close(window, qapp)
    db.close()


def test_changing_the_second_box_model_sends_the_next_message_there(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr("monitor_maid.ui.main_window.grok_available", lambda: True)
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    _quiet_model_list(window)
    window.show()
    qapp.processEvents()
    window.orchestrator.new_session(cwd=str(tmp_path), title="Alpha")
    qapp.processEvents()
    window.composer.add_button.click()
    qapp.processEvents()
    _use_models(window, ollama=["llama3.2:latest"], grok=["grok-test"])
    lane0 = window.composer.lanes[0].model_key()
    _pick(window, 1, "ollama:")
    window._start_lane(1)
    assert window.composer.lanes[1].binding.model_key.startswith("ollama:")
    _pick(window, 1, "grok:")
    assert window.composer.lanes[1].binding.started
    assert window.composer.lanes[1].binding.model_key == "grok:grok-test"
    assert "Enter submits" in window.status_label.text()
    window.orchestrator._pump = lambda: None
    edit = window.composer.lanes[1].edit
    edit.setPlainText("now grok")
    edit.send.emit()
    qapp.processEvents()

    assert edit.toPlainText() == ""
    job = window.orchestrator.queue[0]
    _sent_to_grok(window, job, "now grok")
    assert window.composer.lanes[0].model_key() == lane0
    assert window.orchestrator.current().title == "Alpha"
    _close(window, qapp)
    db.close()


def test_session_details_model_save_still_sends_from_that_box(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr("monitor_maid.ui.main_window.grok_available", lambda: True)
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    _quiet_model_list(window)
    window.show()
    qapp.processEvents()
    window.orchestrator.new_session(cwd=str(tmp_path), title="Alpha")
    qapp.processEvents()
    window.composer.add_button.click()
    qapp.processEvents()
    _use_models(window, ollama=["llama3.2:latest"], grok=["grok-test"])
    window._apply_model_session_details(
        1,
        name="Alpha",
        folder=str(tmp_path),
        model_key="grok:grok-test",
    )
    qapp.processEvents()
    assert window.composer.lanes[1].model_key() == "grok:grok-test"
    assert "Start its model session" not in window.status_label.text()
    window.orchestrator._pump = lambda: None
    edit = window.composer.lanes[1].edit
    edit.setPlainText("saved grok")
    edit.send.emit()
    qapp.processEvents()

    assert edit.toPlainText() == ""
    job = window.orchestrator.queue[0]
    _sent_to_grok(window, job, "saved grok")
    assert window.orchestrator.current().cwd == str(tmp_path)
    _close(window, qapp)
    db.close()
