"""Wrapper session details. Every model started in a box shares them."""

from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QFrame, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget

from monitor_maid.models import MODE_LABELS, Session


class SessionDetails(QWidget):
    """Name, working folder, and the other facts that belong to the wrapper."""

    change_folder = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setObjectName("sessionDetails")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        note = QLabel(
            "These are the wrapper details shared by every model session: "
            "the name, the working folder, and the history. "
            "Session details on a box edits that model session."
        )
        note.setWordWrap(True)
        note.setObjectName("muted")
        layout.addWidget(note)
        self.body = QPlainTextEdit()
        self.body.setObjectName("sessionDetailBody")
        self.body.setReadOnly(True)
        self.body.setFrameShape(QFrame.Shape.NoFrame)
        layout.addWidget(self.body, 1)
        self.folder_button = QPushButton("Change folder…")
        self.folder_button.setObjectName("changeFolder")
        self.folder_button.setToolTip(
            "Change the wrapper working folder. Every model and every host command uses it."
        )
        self.folder_button.clicked.connect(self.change_folder.emit)
        layout.addWidget(self.folder_button)
        self.show_wrapper(None, [])

    def show_wrapper(self, session: Session | None, models: list[str]) -> None:
        if session is None:
            self.body.setPlainText(
                "No wrapper session is open.\n\n"
                "Start one from a box. The working folder, and the other details here, "
                "belong to that session. Every model you start uses them."
            )
            self.folder_button.setEnabled(False)
            return
        folder = session.cwd.strip() or "(not set)"
        if models:
            model_text = "\n".join(models)
        else:
            model_text = (
                "No model is started yet. Start one from the Session menu on a box. "
                "It uses the working folder above."
            )
        run = MODE_LABELS.get(session.execution_mode, session.execution_mode)
        forward = MODE_LABELS.get(session.grok_relay_mode, session.grok_relay_mode)
        local = session.ollama_model or "(default)"
        self.body.setPlainText(
            f"{session.title}\n"
            f"{session.status}\n\n"
            f"Working folder\n"
            f"{folder}\n"
            f"Every model in this session uses this folder. Host commands run here.\n\n"
            f"Models\n"
            f"{model_text}\n\n"
            f"Local model\n"
            f"{local}\n\n"
            f"Run\n"
            f"{run} · auto {session.auto_used}/{session.auto_limit}\n"
            f"Forward\n"
            f"{forward} · forward {session.grok_relay_used}/{session.grok_relay_limit}\n\n"
            f"Opened\n"
            f"{session.created_at}\n"
            f"Updated\n"
            f"{session.updated_at}\n"
        )
        self.folder_button.setEnabled(True)
