"""One to three input lanes. Each lane picks any registered model."""

from __future__ import annotations

from dataclasses import dataclass

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from monitor_maid.agents import SESSION_BACKENDS
from monitor_maid.registry import RegisteredModel

MAX_LANES = 3


class ModelCombo(QComboBox):
    """Model list. Opening it asks the window to refresh registered models.

    The window must not rebuild this list while the popup is open. Rebuilding
    calls clear(), which closes the popup and puts the old model back. The
    combo's view() is often hidden even while that popup is open, so the open
    combo is recorded on the window instead.
    """

    def showPopup(self) -> None:  # noqa: N802
        window = self.window()
        if window is not None:
            window._model_popup_combo = self
        refresh = getattr(window, "_refresh_model_list", None)
        if callable(refresh):
            refresh()
        super().showPopup()

    def hidePopup(self) -> None:  # noqa: N802
        super().hidePopup()
        window = self.window()
        if window is None:
            return
        if getattr(window, "_model_popup_combo", None) is self:
            window._model_popup_combo = None
        if getattr(window, "_model_names_pending", False):
            window._model_names_pending = False
            fill = getattr(window, "_fill_model_combo", None)
            if callable(fill):
                fill()


class _Edit(QPlainTextEdit):
    send = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.enter_submits = True

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        enter = event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}
        mods = event.modifiers()
        ctrl = bool(
            mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        )
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        if enter and ctrl and shift:
            return
        if enter and ctrl:
            if self.enter_submits:
                self.insertPlainText("\n")
            else:
                self.send.emit()
            return
        if enter and self.enter_submits and not shift:
            self.send.emit()
            return
        super().keyPressEvent(event)


@dataclass
class LaneBinding:
    """Model session attached to one box. The wrapper session owns the history."""

    started: bool = False
    bound: bool = False
    session_id: str = ""
    pending_session_id: str = ""
    always_approve: bool = False
    model_key: str = ""
    # The agent this box talks to, such as local, claude or grok.
    handle: str = ""


class InputLane(QWidget):
    """Model menu, session menu, and the text box under them."""

    send = pyqtSignal()
    action = pyqtSignal(str)
    model_changed = pyqtSignal(str)
    close_requested = pyqtSignal()

    def __init__(self, index: int):
        super().__init__()
        self.index = index
        self.binding = LaneBinding()
        # A restored model that is not in the menu yet, such as a named Grok
        # model before `grok models` answers. Cleared when it appears or the
        # person picks a model.
        self.wanted_key = ""
        self.setObjectName(f"lane{index}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        self.model = ModelCombo()
        self.model.setObjectName(f"laneModel{index}")
        self.model.setMinimumWidth(160)
        self.model.setToolTip("Every model registered in the wrapper. Start it in this box.")
        self.name_edit = QLineEdit()
        self.name_edit.setObjectName(f"laneName{index}")
        self.name_edit.setPlaceholderText("Session name")
        self.name_edit.setMinimumWidth(140)
        self.name_edit.setToolTip(
            "Wrapper session name. Every model started from these boxes shares it, "
            "and the history stays with it."
        )
        self.session_button = QToolButton()
        self.session_button.setObjectName(f"laneSession{index}")
        self.session_button.setText("Session")
        self.session_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.session_button.setToolTip("Start, resume, or end the model session in this box.")
        self.session_menu = QMenu(self.session_button)
        self.session_button.setMenu(self.session_menu)
        self.close_button = QPushButton("−")
        self.close_button.setObjectName(f"laneClose{index}")
        self.close_button.setFixedSize(22, 22)
        self.close_button.setToolTip("Close this box and end its model session.")
        self.close_button.clicked.connect(self.close_requested.emit)
        self.close_button.setVisible(index > 0)
        self.handle_label = QLabel("")
        self.handle_label.setObjectName(f"laneHandle{index}")
        self.handle_label.setToolTip(
            "This box's agent. Other models hand it work with a maid-to fence "
            "that names this handle."
        )
        header.addWidget(self.handle_label)
        header.addWidget(self.model, 1)
        header.addWidget(self.name_edit, 1)
        header.addWidget(self.session_button)
        header.addWidget(self.close_button)
        layout.addLayout(header)
        self.edit = _Edit()
        self.edit.setObjectName("localInput" if index == 0 else f"laneInput{index}")
        self.edit.setMinimumHeight(90)
        layout.addWidget(self.edit, 1)
        self.model.currentIndexChanged.connect(self._model_picked)
        self.edit.send.connect(self.send.emit)
        self._rebuild_menu("")

    def model_key(self) -> str:
        value = self.model.currentData()
        return str(value) if value else ""

    def _model_picked(self, _index: int) -> None:
        self.wanted_key = ""
        key = self.model_key()
        self._rebuild_menu(key)
        self._apply_placeholder()
        self.model_changed.emit(key)

    def _rebuild_menu(self, key: str) -> None:
        self.session_menu.clear()
        self.session_menu.addAction("Start session", lambda: self.action.emit("start"))
        self.session_menu.addAction("Resume session", lambda: self.action.emit("resume"))
        self.session_menu.addAction("End session", lambda: self.action.emit("end"))
        self.session_menu.addAction("Session details", lambda: self.action.emit("details"))
        backend = key.split(":", 1)[0]
        if backend in SESSION_BACKENDS:
            self.session_menu.addSeparator()
            self.session_menu.addAction(
                "Delegate to local",
                lambda: self.action.emit("interact"),
            )
            self.session_menu.addAction(
                "Export transcript…",
                lambda: self.action.emit("export"),
            )
            self.session_menu.addAction(
                "Delete session…",
                lambda: self.action.emit("delete"),
            )

    def _apply_placeholder(self) -> None:
        label = self.model.currentText() or "the model"
        if self.edit.enter_submits:
            keys = "Enter to send, ⌘/Ctrl+Enter for a new line."
        else:
            keys = "⌘/Ctrl+Enter to send, Enter for a new line."
        self.edit.setPlaceholderText(
            f"Message {label}. {keys} History stays on the wrapper session."
        )

    def show_handle(self, handle: str) -> None:
        self.handle_label.setText(f"@{handle}" if handle else "")

    def set_index(self, index: int) -> None:
        """Renumber this box after another box closes."""
        self.index = index
        self.setObjectName(f"lane{index}")
        self.model.setObjectName(f"laneModel{index}")
        self.name_edit.setObjectName(f"laneName{index}")
        self.session_button.setObjectName(f"laneSession{index}")
        self.close_button.setObjectName(f"laneClose{index}")
        self.edit.setObjectName("localInput" if index == 0 else f"laneInput{index}")
        self.close_button.setVisible(index > 0)


class Composer(QFrame):
    """Input boxes on the right, under history. One is visible until the plus is used."""

    sent = pyqtSignal(int, str)
    action = pyqtSignal(int, str)
    model_changed = pyqtSignal(int, str)
    enter_mode_changed = pyqtSignal(bool)
    session_name_changed = pyqtSignal(str)
    lane_close = pyqtSignal(int)

    def __init__(self):
        super().__init__()
        self.setObjectName("composer")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self._models: list[RegisteredModel] = []
        self.lanes: list[InputLane] = []
        self._syncing_name = False
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        row = QHBoxLayout()
        self.input_split = QSplitter(Qt.Orientation.Horizontal)
        self.input_split.setObjectName("inputSplit")
        self.input_split.setChildrenCollapsible(False)
        self.input_split.setHandleWidth(8)
        row.addWidget(self.input_split, 1)
        self.add_button = QPushButton("+")
        self.add_button.setObjectName("addInput")
        self.add_button.setFixedWidth(36)
        self.add_button.setToolTip("Add an input box. Three is the maximum.")
        self.add_button.clicked.connect(self.add_lane)
        row.addWidget(self.add_button)
        root.addLayout(row)
        self.enter_sends = QCheckBox("Enter sends")
        self.enter_sends.setObjectName("enterSends")
        self.enter_sends.setChecked(True)
        self.enter_sends.setToolTip(
            "Applies to every box. When on, Enter submits and ⌘/Ctrl+Enter starts a new line. "
            "When off, ⌘/Ctrl+Enter submits and Enter starts a new line."
        )
        root.addWidget(self.enter_sends)
        self.enter_sends.toggled.connect(self._on_enter_toggled)
        self.add_lane()

    @property
    def local_edit(self) -> _Edit:
        """The first box. History seeding writes the draft here."""
        return self.lanes[0].edit

    def add_lane(self) -> InputLane | None:
        if len(self.lanes) >= MAX_LANES:
            self.add_button.hide()
            return None
        index = len(self.lanes)
        lane = InputLane(index)
        lane.edit.enter_submits = self.enter_sends.isChecked()
        lane.send.connect(lambda lane=lane: self._send_lane(lane))
        lane.action.connect(lambda name, lane=lane: self.action.emit(lane.index, name))
        lane.model_changed.connect(lambda key, lane=lane: self.model_changed.emit(lane.index, key))
        lane.name_edit.textChanged.connect(self._lane_name_edited)
        lane.close_requested.connect(lambda lane=lane: self.lane_close.emit(lane.index))
        shared = self.session_name()
        self.lanes.append(lane)
        self.input_split.addWidget(lane)
        self.input_split.setStretchFactor(index, 1)
        self._fill_lane(lane, prefer_key="")
        if shared:
            self.set_session_name(shared)
        lane._apply_placeholder()
        if len(self.lanes) >= MAX_LANES:
            self.add_button.hide()
        else:
            self.add_button.show()
        return lane

    def remove_lane(self, index: int) -> None:
        """Remove a box other than the first. The caller ends its model session first."""
        if index <= 0 or index >= len(self.lanes):
            return
        lane = self.lanes.pop(index)
        lane.setParent(None)
        lane.deleteLater()
        for position, remaining in enumerate(self.lanes):
            remaining.set_index(position)
            self.input_split.setStretchFactor(position, 1)
        if len(self.lanes) < MAX_LANES:
            self.add_button.show()

    def set_models(self, models: list[RegisteredModel]) -> None:
        self._models = list(models)
        for lane in self.lanes:
            self._fill_lane(lane, prefer_key=lane.wanted_key or lane.model_key())
            if lane.wanted_key and lane.model_key() == lane.wanted_key:
                lane.wanted_key = ""

    def show_model(self, index: int, key: str) -> None:
        """Show key in a box's model menu without reporting a change of model."""
        if not 0 <= index < len(self.lanes):
            return
        lane = self.lanes[index]
        found = self._preferred_index(lane.model, key)
        lane.wanted_key = "" if lane.model.itemData(found) == key else key
        lane.model.blockSignals(True)
        if found >= 0:
            lane.model.setCurrentIndex(found)
        lane.model.blockSignals(False)
        lane._rebuild_menu(lane.model_key())
        lane._apply_placeholder()

    def session_name(self) -> str:
        """Name typed in the boxes. The same text is on every box."""
        if not self.lanes:
            return ""
        return self.lanes[0].name_edit.text()

    def set_session_name(self, name: str) -> None:
        """Show this wrapper name on every box without treating it as a new edit."""
        target = " ".join(name.split())
        self._syncing_name = True
        try:
            for lane in self.lanes:
                if " ".join(lane.name_edit.text().split()) != target:
                    lane.name_edit.setText(name)
        finally:
            self._syncing_name = False

    def _lane_name_edited(self, text: str) -> None:
        if self._syncing_name:
            return
        self.set_session_name(text)
        self.session_name_changed.emit(text)

    def model_at(self, index: int) -> RegisteredModel | None:
        if index < 0 or index >= len(self.lanes):
            return None
        key = self.lanes[index].model_key()
        for model in self._models:
            if model.key == key:
                return model
        return None

    def set_enter_submits(self, enabled: bool) -> None:
        self.enter_sends.blockSignals(True)
        self.enter_sends.setChecked(enabled)
        self.enter_sends.blockSignals(False)
        self._apply_enter_mode(enabled)

    def set_input_enabled(self, enabled: bool) -> None:
        for lane in self.lanes:
            lane.edit.setEnabled(enabled)
        self.enter_sends.setEnabled(enabled)

    def focus_lane(self, index: int) -> None:
        if 0 <= index < len(self.lanes):
            self.lanes[index].edit.setFocus()

    def restore(self, index: int, text: str) -> None:
        if 0 <= index < len(self.lanes):
            self.lanes[index].edit.setPlainText(text)
            self.lanes[index].edit.setFocus()

    def _fill_lane(self, lane: InputLane, *, prefer_key: str) -> None:
        # Leave an open menu alone. The click has not been committed yet, and
        # clear() would discard it. hidePopup applies the new list afterwards.
        window = lane.model.window()
        if getattr(window, "_model_popup_combo", None) is lane.model:
            window._model_names_pending = True
            return
        lane.model.blockSignals(True)
        lane.model.clear()
        for model in self._models:
            lane.model.addItem(model.label, model.key)
        index = self._preferred_index(lane.model, prefer_key)
        if index >= 0:
            lane.model.setCurrentIndex(index)
        lane.model.blockSignals(False)
        lane._rebuild_menu(lane.model_key())
        lane._apply_placeholder()

    def _preferred_index(self, combo: QComboBox, prefer_key: str) -> int:
        """Keep this box on the model it already chose.

        A later model list can replace the plain "Grok" entry with named Grok
        models. That box stays on Grok. It does not jump back to the first
        Ollama model, which is what the other box may still be using.
        """
        if prefer_key:
            found = combo.findData(prefer_key)
            if found >= 0:
                return found
            backend = prefer_key.split(":", 1)[0]
            for index in range(combo.count()):
                if str(combo.itemData(index) or "").startswith(f"{backend}:"):
                    return index
        return 0 if combo.count() else -1

    def _send_lane(self, lane: InputLane) -> None:
        text = lane.edit.toPlainText()
        if not text.strip():
            return
        lane.edit.clear()
        self.sent.emit(lane.index, text)

    def _on_enter_toggled(self, checked: bool) -> None:
        self._apply_enter_mode(checked)
        self.enter_mode_changed.emit(checked)

    def _apply_enter_mode(self, enter_submits: bool) -> None:
        for lane in self.lanes:
            lane.edit.enter_submits = enter_submits
            lane._apply_placeholder()
