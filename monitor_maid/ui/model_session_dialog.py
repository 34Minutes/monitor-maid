"""Details for the model session in one input box."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from monitor_maid.registry import RegisteredModel


class ModelSessionDialog(QDialog):
    """Name and folder are the wrapper's. The model belongs to this box."""

    def __init__(
        self,
        *,
        box: int,
        name: str,
        folder: str,
        models: list[RegisteredModel],
        model_key: str,
        status: str,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"Session details · Box {box}")
        self.choice_name = ""
        self.choice_folder = ""
        self.choice_model_key = model_key
        layout = QVBoxLayout(self)
        note = QLabel(
            "This is the model session in this box. It shares the wrapper name and "
            "working folder. History stays on the wrapper. The model is this box's own."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        form = QFormLayout()
        self.name = QLineEdit(name)
        self.name.setPlaceholderText("Wrapper session name")
        folder_row = QWidget()
        folder_layout = QHBoxLayout(folder_row)
        folder_layout.setContentsMargins(0, 0, 0, 0)
        self.folder = QLineEdit(folder)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        folder_layout.addWidget(self.folder, 1)
        folder_layout.addWidget(browse)
        self.model = QComboBox()
        self.model.setObjectName("modelSessionModel")
        for item in models:
            self.model.addItem(item.label, item.key)
        index = self.model.findData(model_key)
        if index >= 0:
            self.model.setCurrentIndex(index)
        form.addRow("Name", self.name)
        form.addRow("Folder", folder_row)
        form.addRow("Model", self.model)
        layout.addLayout(form)
        state = QLabel(status)
        state.setWordWrap(True)
        state.setObjectName("muted")
        layout.addWidget(state)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Save")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(560, 280)

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Working folder", self.folder.text())
        if chosen:
            self.folder.setText(chosen)

    def _accept(self) -> None:
        folder = self.folder.text().strip()
        path = Path(folder).expanduser()
        if folder and not path.is_dir():
            self.folder.setFocus()
            return
        self.choice_name = " ".join(self.name.text().split())
        self.choice_folder = str(path.resolve()) if folder else ""
        self.choice_model_key = str(self.model.currentData() or "")
        self.accept()
