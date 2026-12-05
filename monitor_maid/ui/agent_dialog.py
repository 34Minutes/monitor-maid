"""Name a wrapper session, or resume a headless model session into it."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


class WrapperSessionDialog(QDialog):
    """Name and folder for the wrapper session. History belongs to this name."""

    def __init__(self, folder: str, parent=None, name: str = "", on_name=None):
        super().__init__(parent)
        self.setWindowTitle("Wrapper session")
        self.choice_name = ""
        self.choice_folder = ""
        layout = QVBoxLayout(self)
        text = QLabel(
            "This name is the wrapper session. Chat history stays with it, "
            "whichever model you start in an input box. Host commands run in this folder."
        )
        text.setWordWrap(True)
        layout.addWidget(text)
        form = QFormLayout()
        self.name = QLineEdit()
        self.name.setPlaceholderText("New session")
        if name:
            self.name.setText(name)
        if on_name is not None:
            self.name.textChanged.connect(on_name)
        folder_row = QWidget()
        folder_layout = QHBoxLayout(folder_row)
        folder_layout.setContentsMargins(0, 0, 0, 0)
        self.folder = QLineEdit(folder or str(Path.home()))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        folder_layout.addWidget(self.folder, 1)
        folder_layout.addWidget(browse)
        form.addRow("Name", self.name)
        form.addRow("Folder", folder_row)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Create session")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(560, 220)

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Session folder", self.folder.text())
        if chosen:
            self.folder.setText(chosen)

    def _accept(self) -> None:
        folder = self.folder.text().strip()
        path = Path(folder).expanduser()
        if not folder or not path.is_dir():
            self.folder.setFocus()
            return
        self.choice_folder = str(path.resolve())
        self.choice_name = " ".join(self.name.text().split())
        self.accept()


class AgentResumeDialog(QDialog):
    """Pick an existing headless session. The wrapper session keeps the history."""

    _listed = pyqtSignal(int, object, str)

    def __init__(
        self,
        *,
        title: str,
        directory: str,
        loader: Callable[[str], list],
        parent=None,
        folder_locked: bool = False,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(760, 480)
        self._loader = loader
        self._generation = 0
        self._sessions: list = []
        self.choice_id = ""
        self.choice_directory = ""
        self._folder_locked = folder_locked
        self._listed.connect(self._show_sessions, Qt.ConnectionType.QueuedConnection)

        layout = QVBoxLayout(self)
        if folder_locked:
            intro_text = (
                "Resume a session from the wrapper working folder. "
                "That folder stays with the wrapper. Every model uses it."
            )
        else:
            intro_text = (
                "Resume a session that already exists. Turns land in the wrapper session "
                "that is open now. The model window stays closed."
            )
        intro = QLabel(intro_text)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        directory_row = QWidget()
        directory_layout = QHBoxLayout(directory_row)
        directory_layout.setContentsMargins(0, 0, 0, 0)
        self.directory = QLineEdit(directory)
        self.directory.setReadOnly(folder_locked)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        browse.setVisible(not folder_locked)
        self.list_button = QPushButton("List sessions")
        self.list_button.clicked.connect(self._refresh)
        directory_layout.addWidget(self.directory, 1)
        directory_layout.addWidget(browse)
        directory_layout.addWidget(self.list_button)
        layout.addWidget(directory_row)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Session ID", "Updated", "Status", "Summary"])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._row_picked)
        layout.addWidget(self.table, 1)

        form = QFormLayout()
        self.paste_id = QLineEdit()
        self.paste_id.setPlaceholderText("Session id to resume")
        form.addRow("Resume id", self.paste_id)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Resume")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh()

    def _browse(self) -> None:
        if self._folder_locked:
            return
        chosen = QFileDialog.getExistingDirectory(self, "Session folder", self.directory.text())
        if chosen:
            self.directory.setText(chosen)
            self._refresh()

    def _refresh(self) -> None:
        self._generation += 1
        generation = self._generation
        directory = self.directory.text().strip()
        self.status.setText("Listing sessions…")
        self.list_button.setEnabled(False)

        def work() -> None:
            try:
                rows = self._loader(directory)
                error = ""
            except Exception as exc:  # noqa: BLE001 — shown in the dialog
                rows = []
                error = str(exc)
            try:
                self._listed.emit(generation, rows, error)
            except RuntimeError:
                return

        threading.Thread(target=work, name="monitor-maid-resume", daemon=True).start()

    def _show_sessions(self, generation: int, rows: object, error: str) -> None:
        if generation != self._generation:
            return
        self.list_button.setEnabled(True)
        self._sessions = list(rows) if isinstance(rows, list) else []
        self.table.setRowCount(len(self._sessions))
        for index, item in enumerate(self._sessions):
            values = (
                getattr(item, "session_id", ""),
                getattr(item, "updated", ""),
                getattr(item, "status", ""),
                getattr(item, "summary", ""),
            )
            for column, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                self.table.setItem(index, column, cell)
        if error:
            self.status.setText(error)
        elif not self._sessions:
            self.status.setText("No sessions in that folder.")
        else:
            self.status.setText(f"{len(self._sessions)} session(s).")

    def _row_picked(self) -> None:
        row = self.table.currentRow()
        if 0 <= row < len(self._sessions):
            self.paste_id.setText(self._sessions[row].session_id)

    def _accept(self) -> None:
        session_id = self.paste_id.text().strip()
        directory = self.directory.text().strip()
        path = Path(directory).expanduser()
        if not session_id or not directory or not path.is_dir():
            self.status.setText("Choose a folder that exists and a session id.")
            return
        self.choice_id = session_id
        self.choice_directory = str(path.resolve())
        self.accept()
