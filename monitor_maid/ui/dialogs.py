"""Settings, approval, recovery, and question dialogs."""

from __future__ import annotations

import os
import threading
from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from monitor_maid.config import Settings
from monitor_maid.grok_build import GrokBuildError, grok_available, probe_grok, validate_directory
from monitor_maid.context import build_history_items
from monitor_maid.db import Database
from monitor_maid.models import (
    ACTOR_NAMES,
    MODE_LABELS,
    ApprovalRequest,
    ApprovalResult,
    ForwardRequest,
    HistoryItem,
)
from monitor_maid.ollama_client import OllamaClient, same_model
from monitor_maid.policy import compile_denylist


class RecoveryDialog(QDialog):
    def __init__(self, title: str, status: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Recover session")
        self.choice = "resume"
        layout = QVBoxLayout(self)
        state = "was still open" if status == "open" else "was interrupted while writing a summary"
        label = QLabel(
            f"Monitor Maid did not exit cleanly.\n\n"
            f"“{title}” {state}. You can resume it, ask the local model for a summary now, "
            "or close it without a summary."
        )
        label.setWordWrap(True)
        layout.addWidget(label)
        row = QHBoxLayout()
        resume = QPushButton("Resume")
        resume.setObjectName("primary")
        summarise = QPushButton("Summarise and close")
        abandon = QPushButton("Close without summary")
        row.addWidget(resume)
        row.addWidget(summarise)
        row.addWidget(abandon)
        layout.addLayout(row)
        resume.clicked.connect(lambda: self._pick("resume"))
        summarise.clicked.connect(lambda: self._pick("summarise"))
        abandon.clicked.connect(lambda: self._pick("abandon"))
        self.resize(520, 180)

    def _pick(self, choice: str) -> None:
        self.choice = choice
        self.accept()


class EndSessionDialog(QDialog):
    """Cancel leaves the session open. Yes stores a summary. No closes without one."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("End session")
        self.choice = "cancel"
        self.resize(480, 180)
        layout = QVBoxLayout(self)
        label = QLabel(
            "End this session and store a summary?\n\n"
            "Yes asks the local model, unless the session is very short. "
            "No closes it and does not store a summary. "
            "Cancel leaves it open."
        )
        label.setWordWrap(True)
        layout.addWidget(label)
        row = QHBoxLayout()
        self.cancel_button = QPushButton("Cancel")
        self.yes_button = QPushButton("Yes")
        self.yes_button.setObjectName("primary")
        self.yes_button.setDefault(True)
        self.no_button = QPushButton("No")
        row.addWidget(self.cancel_button)
        row.addWidget(self.yes_button)
        row.addWidget(self.no_button)
        layout.addLayout(row)
        self.cancel_button.clicked.connect(lambda: self._pick("cancel"))
        self.yes_button.clicked.connect(lambda: self._pick("yes"))
        self.no_button.clicked.connect(lambda: self._pick("no"))

    def _pick(self, choice: str) -> None:
        self.choice = choice
        if choice == "cancel":
            self.reject()
        else:
            self.accept()

    def reject(self) -> None:  # noqa: N802
        self.choice = "cancel"
        super().reject()


class AskDialog(QDialog):
    def __init__(self, title: str, intro: str, default: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(560, 280)
        layout = QVBoxLayout(self)
        label = QLabel(intro)
        label.setWordWrap(True)
        layout.addWidget(label)
        self.edit = QPlainTextEdit(default)
        layout.addWidget(self.edit, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def question(self) -> str:
        return self.edit.toPlainText().strip()


class ApprovalDialog(QDialog):
    def __init__(self, request: ApprovalRequest, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Host command" if not request.blocked else "Command blocked")
        self.resize(680, 480)
        self.outcome = ApprovalResult("reject")
        layout = QVBoxLayout(self)
        intro = QLabel(f"{request.op}  ·  {request.reason}")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        if request.warnings:
            warning = QLabel("\n".join(request.warnings))
            warning.setObjectName("warning")
            warning.setWordWrap(True)
            layout.addWidget(warning)
        form = QFormLayout()
        self.command = QPlainTextEdit(request.command)
        self.command.setMinimumHeight(80)
        self.path = QLineEdit(request.path or "")
        self.file_content = QPlainTextEdit(request.file_content or "")
        self.cwd = QLineEdit(request.cwd or "")
        if request.op in {"shell", "start_process"}:
            form.addRow("Command", self.command)
            form.addRow("Working directory", self.cwd)
        elif request.op == "write_file":
            form.addRow("Path", self.path)
            form.addRow("Content", self.file_content)
        elif request.op == "read_file":
            form.addRow("Path", self.path)
        else:
            self.command.setReadOnly(True)
            form.addRow("Request", self.command)
        layout.addLayout(form)
        if request.blocked:
            self.command.setReadOnly(True)
            self.path.setReadOnly(True)
            self.file_content.setReadOnly(True)
            self.cwd.setReadOnly(True)
        if request.review_text or request.review_error:
            review = QPlainTextEdit(request.review_error or request.review_text or "")
            review.setReadOnly(True)
            review.setMinimumHeight(80)
            layout.addWidget(QLabel("Grok review (the local model does not see this)"))
            layout.addWidget(review)
        row = QHBoxLayout()
        self.reject_button = QPushButton("Close" if request.blocked else "Reject")
        self.review_button = QPushButton("Ask Grok to review")
        self.approve_button = QPushButton("Approve")
        self.approve_button.setObjectName("primary")
        self.review_button.setEnabled(request.allow_review)
        if not request.allow_review:
            self.review_button.setToolTip(
                "Install Grok Build so the grok command is on PATH."
            )
        if request.blocked:
            self.approve_button.setEnabled(False)
            self.review_button.setEnabled(False)
        row.addWidget(self.reject_button)
        row.addWidget(self.review_button)
        row.addStretch(1)
        row.addWidget(self.approve_button)
        layout.addLayout(row)
        self.reject_button.clicked.connect(self.reject)
        self.approve_button.clicked.connect(self._approve)
        self.review_button.clicked.connect(self._review)

    def _capture(self, decision: str) -> ApprovalResult:
        return ApprovalResult(
            decision=decision,
            command=self.command.toPlainText(),
            path=self.path.text().strip(),
            file_content=self.file_content.toPlainText(),
            cwd=self.cwd.text().strip(),
        )

    def _approve(self) -> None:
        self.outcome = self._capture("approve")
        self.accept()

    def _review(self) -> None:
        self.outcome = self._capture("review")
        self.accept()


class ForwardDialog(QDialog):
    def __init__(self, request: ForwardRequest, parent=None):
        super().__init__(parent)
        target = request.target or "local"
        source = request.source or "host"
        self.setWindowTitle(f"Hand off to @{target}")
        self.resize(640, 360)
        self.accepted_forward = False
        layout = QVBoxLayout(self)
        if request.kind == "results":
            text = f"Send these host results back to @{target}, which asked for the commands?"
        elif request.kind == "tool":
            text = (
                f"@{source} asked Monitor Maid to run this on the computer. "
                "The command still goes through the approval rules."
            )
        elif request.kind == "return":
            text = f"Send @{source}'s outcome back to @{target}, which handed it the task?"
        else:
            text = (
                f"@{source} wants to hand this task to @{target}. "
                "A local model is not told where it came from."
            )
        intro = QLabel(
            text + " Don't send stops the rest of this hand-off chain."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        if request.warnings:
            warning = QLabel("\n".join(request.warnings))
            warning.setObjectName("warning")
            warning.setWordWrap(True)
            layout.addWidget(warning)
        body = QPlainTextEdit(request.text)
        body.setReadOnly(True)
        layout.addWidget(body, 1)
        row = QHBoxLayout()
        reject = QPushButton("Don't send")
        accept = QPushButton(f"Send to @{target}")
        accept.setObjectName("primary")
        row.addWidget(reject)
        row.addStretch(1)
        row.addWidget(accept)
        layout.addLayout(row)
        reject.clicked.connect(self.reject)
        accept.clicked.connect(self._accept)

    def _accept(self) -> None:
        self.accepted_forward = True
        self.accept()


def select_installed_model(current: str, names: list[str]) -> tuple[str, list[str], str]:
    """Pick the combo value after Ollama reports `names`.

    An editable combo keeps whatever text was already there. If that text is
    not an installed model, the closed field still looks unchanged after a
    refresh, and the completer hides every non-matching row. Snap to the
    installed name instead.
    """
    current = current.strip()
    cleaned: list[str] = []
    seen: set[str] = set()
    for name in names:
        name = name.strip()
        if name and name not in seen:
            seen.add(name)
            cleaned.append(name)
    if not cleaned:
        return current, [], "Ollama reported no installed models."
    if current in cleaned:
        return current, cleaned, "Installed: " + ", ".join(cleaned)
    canonical = f"{current}:latest" if current and ":" not in current else ""
    if canonical in cleaned:
        return canonical, cleaned, "Installed: " + ", ".join(cleaned)
    chosen = cleaned[0]
    if current:
        note = f"{current} is not installed. Selected {chosen}."
    else:
        note = f"Selected {chosen}."
    note += " Save to use it for this session."
    if len(cleaned) > 1:
        note += " Installed: " + ", ".join(cleaned)
    return chosen, cleaned, note


class SettingsDialog(QDialog):
    _probe_done = pyqtSignal(int, bool, str, str)

    def __init__(self, db, parent=None):
        super().__init__(parent)
        self.db = db
        self.setWindowTitle("Settings")
        self.resize(720, 680)
        self._probe_gen = 0
        self._listed = False
        self._probe_done.connect(self._show_probe, Qt.ConnectionType.QueuedConnection)
        settings = Settings.load(db)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.ollama_url = QLineEdit(settings.ollama_url)
        self.ollama_model = QComboBox()
        self.ollama_model.setEditable(True)
        self.ollama_model.setCompleter(None)
        self.ollama_model.setCurrentText(settings.ollama_model)
        self.model_note = QLabel("Refresh models to list what Ollama has installed.")
        self.model_note.setObjectName("muted")
        self.model_note.setWordWrap(True)
        self.ollama_timeout = QSpinBox()
        self.ollama_timeout.setRange(10, 3600)
        self.ollama_timeout.setValue(settings.ollama_timeout)
        self.ollama_num_ctx = QSpinBox()
        self.ollama_num_ctx.setRange(0, 1_048_576)
        self.ollama_num_ctx.setSingleStep(4096)
        self.ollama_num_ctx.setSpecialValueText("Automatic")
        self.ollama_num_ctx.setValue(settings.ollama_num_ctx)
        self.ollama_num_ctx.setToolTip(
            "How many tokens of chat Ollama keeps. Ollama silently drops the start of a "
            "longer chat. Automatic keeps a context the model's Modelfile sets, and "
            "otherwise uses the model's own limit, up to 16384. A larger context uses "
            "more memory."
        )
        refresh = QPushButton("Refresh models")
        refresh.clicked.connect(self._refresh_models)
        model_row = QWidget()
        model_layout = QHBoxLayout(model_row)
        model_layout.setContentsMargins(0, 0, 0, 0)
        model_layout.addWidget(self.ollama_model, 1)
        model_layout.addWidget(refresh)
        self._kept_xai = settings
        self.exec_mode = QComboBox()
        self.relay_mode = QComboBox()
        for mode, label in MODE_LABELS.items():
            self.exec_mode.addItem(label, mode)
            self.relay_mode.addItem(label, mode)
        self.exec_mode.setCurrentIndex(max(0, self.exec_mode.findData(settings.default_execution_mode)))
        self.relay_mode.setCurrentIndex(max(0, self.relay_mode.findData(settings.default_route_mode)))
        self.auto_limit = QSpinBox()
        self.auto_limit.setRange(0, 100)
        self.auto_limit.setValue(settings.default_auto_limit)
        self.relay_limit = QSpinBox()
        self.relay_limit.setRange(0, 100)
        self.relay_limit.setValue(settings.default_route_limit)
        self.relay_limit.setToolTip(
            "How many Grok and local round trips one Interact with Local click may run. "
            "The toolbar uses the same number and can be changed while Interact is running."
        )
        self.command_timeout = QSpinBox()
        self.command_timeout.setRange(1, 600)
        self.command_timeout.setValue(settings.command_timeout)
        self.summary_timeout = QSpinBox()
        self.summary_timeout.setRange(5, 600)
        self.summary_timeout.setValue(settings.summary_timeout)
        self.budget = QSpinBox()
        self.budget.setRange(2000, 500_000)
        self.budget.setSingleStep(1000)
        self.budget.setValue(settings.context_budget)
        self.review_first = QCheckBox("Ask Grok to review a command before it can run automatically")
        self.review_first.setChecked(settings.grok_review_before_exec)
        self._monitor_default = settings.monitor_default
        self.denylist = QPlainTextEdit(settings.denylist)
        self.denylist.setMinimumHeight(140)
        form.addRow("Ollama URL", self.ollama_url)
        form.addRow("Ollama model", model_row)
        form.addRow("", self.model_note)
        form.addRow("Ollama timeout (s)", self.ollama_timeout)
        form.addRow("Ollama context (tokens)", self.ollama_num_ctx)
        form.addRow("Default execution", self.exec_mode)
        form.addRow("Auto limit N", self.auto_limit)
        form.addRow("Default hand-offs", self.relay_mode)
        form.addRow("Hand-off limit N", self.relay_limit)
        form.addRow("Command timeout (s)", self.command_timeout)
        form.addRow("Summary timeout (s)", self.summary_timeout)
        form.addRow("Context budget (chars)", self.budget)
        layout.addLayout(form)
        grok_note = QLabel(
            "Grok uses the grok command on PATH. Sign in with grok login. "
            "Choose the directory and session from the Grok menu. "
            "XAI_API_KEY is read by that command, not by this app."
        )
        grok_note.setWordWrap(True)
        grok_note.setObjectName("muted")
        layout.addWidget(grok_note)
        layout.addWidget(self.review_first)
        layout.addWidget(QLabel("Dangerous-command denylist (one regex per line)"))
        layout.addWidget(self.denylist, 1)
        probes = QHBoxLayout()
        test_ollama = QPushButton("Test Ollama")
        self.test_grok = QPushButton("Test grok")
        test_ollama.clicked.connect(self._test_ollama)
        self.test_grok.clicked.connect(self._test_grok)
        self._apply_grok_state()
        probes.addWidget(test_ollama)
        probes.addWidget(self.test_grok)
        probes.addStretch(1)
        layout.addLayout(probes)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self) -> None:
        _patterns, errors = compile_denylist(self.denylist.toPlainText())
        if errors:
            QMessageBox.warning(self, "Denylist", "Fix these regexes before saving:\n" + "\n".join(errors))
            return
        mode = self.exec_mode.currentData() or "manual"
        relay = self.relay_mode.currentData() or "manual"
        settings = Settings(
            ollama_url=self.ollama_url.text().strip(),
            ollama_model=self.ollama_model.currentText().strip(),
            ollama_timeout=self.ollama_timeout.value(),
            ollama_num_ctx=self.ollama_num_ctx.value(),
            xai_api_key=self._kept_xai.xai_api_key,
            xai_model=self._kept_xai.xai_model,
            xai_base_url=self._kept_xai.xai_base_url,
            xai_timeout=self._kept_xai.xai_timeout,
            default_execution_mode=str(mode),
            default_auto_limit=self.auto_limit.value(),
            default_route_mode=str(relay),
            default_route_limit=self.relay_limit.value(),
            command_timeout=self.command_timeout.value(),
            summary_timeout=self.summary_timeout.value(),
            context_budget=self.budget.value(),
            denylist=self.denylist.toPlainText(),
            grok_review_before_exec=self.review_first.isChecked(),
            monitor_default=self._monitor_default,
        )
        settings.save(self.db)
        self.accept()

    def _apply_grok_state(self) -> None:
        ready = grok_available()
        tip = "" if ready else "The grok command is not on PATH."
        self.review_first.setEnabled(ready)
        self.review_first.setToolTip(tip)
        self.test_grok.setEnabled(True)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._listed:
            self._listed = True
            self._probe("ollama-list", quiet=True)

    def _refresh_models(self) -> None:
        self._probe("ollama-list")

    def _test_ollama(self) -> None:
        self._probe("ollama")

    def _test_grok(self) -> None:
        self._probe("grok")

    def _probe(self, kind: str, *, quiet: bool = False) -> None:
        url = self.ollama_url.text().strip()
        self._probe_gen += 1
        generation = self._probe_gen
        if kind != "grok":
            self.model_note.setText("Contacting Ollama…")

        def work() -> None:
            try:
                if kind == "grok":
                    message = probe_grok()
                else:
                    names = OllamaClient(url).list_models()
                    if kind == "ollama-list":
                        message = "MODELS\n" + "\n".join(names)
                    else:
                        message = "Ollama models: " + (", ".join(names) if names else "(none)")
            except GrokBuildError as exc:
                message = str(exc)
            except Exception as exc:  # noqa: BLE001 — shown in the dialog
                message = str(exc)
            self._probe_done.emit(generation, quiet, kind, message)

        threading.Thread(target=work, daemon=True).start()

    def _show_probe(self, generation: int, quiet: bool, kind: str, message: str) -> None:
        if generation != self._probe_gen or not self.isVisible():
            return
        if kind == "ollama-list" and message.startswith("MODELS\n"):
            names = [line for line in message.splitlines()[1:] if line]
            chosen, cleaned, note = select_installed_model(self.ollama_model.currentText(), names)
            self.ollama_model.blockSignals(True)
            self.ollama_model.clear()
            self.ollama_model.addItems(cleaned)
            self.ollama_model.setCurrentText(chosen)
            self.ollama_model.blockSignals(False)
            self.model_note.setText(note)
            return
        if kind != "grok":
            self.model_note.setText(message)
        if not quiet:
            QMessageBox.information(self, "Connection", message)


def model_choices(current: str, names: list[str]) -> tuple[str, list[str]]:
    """Installed names, with the session's model kept even if the list is empty."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for name in names:
        name = name.strip()
        if name and name not in seen:
            seen.add(name)
            cleaned.append(name)
    current = current.strip()
    if not current:
        return (cleaned[0] if cleaned else ""), cleaned
    for name in cleaned:
        if same_model(name, current):
            return name, cleaned
    return current, [current, *cleaned]


class LocalSessionDialog(QDialog):
    """Folder and Ollama model for a new local session. This is not a Grok Build session."""

    def __init__(self, models: list[str], current: str, folder: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("New local session")
        self.choice_model = ""
        self.choice_folder = ""
        layout = QVBoxLayout(self)
        text = QLabel(
            "Host commands in this session run in this folder, and the local model is told that path. "
            "The folder belongs to the wrapper session."
        )
        text.setWordWrap(True)
        layout.addWidget(text)
        form = QFormLayout()
        folder_row = QWidget()
        folder_layout = QHBoxLayout(folder_row)
        folder_layout.setContentsMargins(0, 0, 0, 0)
        self.folder = QLineEdit(folder or str(Path.home()))
        self.folder.setObjectName("localSessionFolder")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        folder_layout.addWidget(self.folder, 1)
        folder_layout.addWidget(browse)
        self.model_combo = QComboBox()
        self.model_combo.setObjectName("localSessionModel")
        self.model_combo.setMinimumWidth(280)
        chosen, names = model_choices(current, models)
        if names:
            self.model_combo.addItems(names)
            index = self.model_combo.findText(chosen)
            if index >= 0:
                self.model_combo.setCurrentIndex(index)
        form.addRow("Working folder", folder_row)
        form.addRow("Ollama model", self.model_combo)
        layout.addLayout(form)
        self.status = QLabel("")
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        row = QHBoxLayout()
        cancel = QPushButton("Cancel")
        self.start_button = QPushButton("Start")
        self.start_button.setObjectName("primary")
        self.start_button.setDefault(True)
        self.start_button.setEnabled(self.model_combo.count() > 0)
        row.addWidget(cancel)
        row.addStretch(1)
        row.addWidget(self.start_button)
        layout.addLayout(row)
        cancel.clicked.connect(self.reject)
        self.start_button.clicked.connect(self._accept)
        self.resize(560, 220)

    def _browse(self) -> None:
        start = self.folder.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Local working folder", start)
        if chosen:
            self.folder.setText(chosen)

    def _accept(self) -> None:
        model = self.model_combo.currentText().strip()
        if not model:
            self.status.setText("Choose a model.")
            return
        try:
            folder = str(validate_directory(self.folder.text()))
        except GrokBuildError as exc:
            self.status.setText(str(exc))
            return
        self.choice_model = model
        self.choice_folder = folder
        self.accept()


class SeedModelDialog(QDialog):
    """Ask which folder and model a session started from earlier notes should use."""

    def __init__(self, models: list[str], current: str, parent=None, folder: str | None = None):
        super().__init__(parent)
        self.setWindowTitle("New session")
        self.choice = ""
        self.folder_choice = ""
        layout = QVBoxLayout(self)
        text = QLabel(
            "Which folder and model should this session use? "
            "Host commands run in the folder."
        )
        text.setWordWrap(True)
        layout.addWidget(text)
        folder_row = QWidget()
        folder_layout = QHBoxLayout(folder_row)
        folder_layout.setContentsMargins(0, 0, 0, 0)
        self.folder = QLineEdit(folder or str(Path.home()))
        self.folder.setObjectName("seedFolder")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        folder_layout.addWidget(self.folder, 1)
        folder_layout.addWidget(browse)
        layout.addWidget(folder_row)
        self.model_combo = QComboBox()
        self.model_combo.setObjectName("seedModel")
        self.model_combo.setMinimumWidth(280)
        chosen, names = model_choices(current, models)
        if names:
            self.model_combo.addItems(names)
            index = self.model_combo.findText(chosen)
            if index >= 0:
                self.model_combo.setCurrentIndex(index)
        layout.addWidget(self.model_combo)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setObjectName("muted")
        layout.addWidget(self.status)
        row = QHBoxLayout()
        cancel = QPushButton("Cancel")
        self.start_button = QPushButton("Start")
        self.start_button.setObjectName("primary")
        self.start_button.setDefault(True)
        self.start_button.setEnabled(self.model_combo.count() > 0)
        row.addWidget(cancel)
        row.addStretch(1)
        row.addWidget(self.start_button)
        layout.addLayout(row)
        cancel.clicked.connect(self.reject)
        self.start_button.clicked.connect(self._accept)

    def _browse(self) -> None:
        start = self.folder.text().strip() or os.getcwd()
        chosen = QFileDialog.getExistingDirectory(self, "Local working folder", start)
        if chosen:
            self.folder.setText(chosen)

    def _accept(self) -> None:
        self.choice = self.model_combo.currentText().strip()
        if not self.choice:
            self.status.setText("Choose a model.")
            return
        try:
            self.folder_choice = str(validate_directory(self.folder.text()))
        except GrokBuildError as exc:
            self.status.setText(str(exc))
            return
        self.accept()


def seed_button_label(kind: str) -> str:
    if kind == "summary":
        return "Start a new session with this summary"
    return "Start a new session with this prompt"


class NoteDialog(QDialog):
    """Read-only summary or prompt, with a way to continue from that text alone."""

    def __init__(self, title: str, heading: str, body: str, seed_label: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.seed = False
        self.resize(640, 440)
        layout = QVBoxLayout(self)
        label = QLabel(heading)
        label.setWordWrap(True)
        layout.addWidget(label)
        self.view = QPlainTextEdit(body)
        self.view.setReadOnly(True)
        layout.addWidget(self.view, 1)
        row = QHBoxLayout()
        self.seed_button = QPushButton(seed_label)
        self.seed_button.setObjectName("primary")
        close = QPushButton("Close")
        row.addWidget(self.seed_button)
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)
        self.seed_button.clicked.connect(self._take)
        close.clicked.connect(self.reject)

    def _take(self) -> None:
        self.seed = True
        self.accept()


class NotesBrowser(QDialog):
    """Every session, and the summaries and prompts stored on it."""

    def __init__(
        self,
        db: Database,
        parent=None,
        current_id: str | None = None,
        protected_id: str | None = None,
    ):
        super().__init__(parent)
        self.db = db
        self.seed_item: HistoryItem | None = None
        self.deleted_ids: list[str] = []
        self.protected_id = protected_id
        self._sessions = []
        self._note_items: list[HistoryItem] = []
        self.setWindowTitle("Summaries and prompts")
        self.resize(880, 520)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Each session keeps the summaries and prompts stored for it. "
            "Open one to start a new session from that text, or delete a session."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        split = QSplitter(Qt.Orientation.Horizontal)
        self.sessions = QListWidget()
        self.notes = QListWidget()
        self.sessions.setMinimumWidth(280)
        split.addWidget(self.sessions)
        split.addWidget(self.notes)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 2)
        layout.addWidget(split, 1)
        self.detail = QLabel("Select a session.")
        self.detail.setObjectName("muted")
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        row = QHBoxLayout()
        self.view_button = QPushButton("View")
        self.view_button.setEnabled(False)
        self.delete_button = QPushButton("Delete session")
        self.delete_button.setObjectName("danger")
        self.delete_button.setEnabled(False)
        self.delete_button.setToolTip("Remove this session, its transcript, and its notes.")
        close = QPushButton("Close")
        row.addWidget(self.view_button)
        row.addWidget(self.delete_button)
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)
        self.delete_button.clicked.connect(self._delete_selected)
        self.sessions.currentRowChanged.connect(self._session_picked)
        self.notes.currentRowChanged.connect(self._note_picked)
        self.notes.itemDoubleClicked.connect(lambda _item: self._view())
        self.view_button.clicked.connect(self._view)
        close.clicked.connect(self.reject)
        self.current_id = current_id
        self._load(current_id)

    def _load(self, current_id: str | None) -> None:
        self._sessions = self.db.list_sessions()
        self.sessions.clear()
        select = 0
        for index, session in enumerate(self._sessions):
            stamp = session.updated_at[:16].replace("T", " ")
            item = QListWidgetItem(f"{session.title}   ·   {session.status}   ·   {stamp}")
            item.setData(Qt.ItemDataRole.UserRole, session.id)
            self.sessions.addItem(item)
            if current_id and session.id == current_id:
                select = index
        if self._sessions:
            self.sessions.setCurrentRow(select)
        else:
            self.detail.setText("No sessions yet.")
            self.delete_button.setEnabled(False)
            self.view_button.setEnabled(False)

    def _session_picked(self, row: int) -> None:
        self.notes.clear()
        self._note_items = []
        self.view_button.setEnabled(False)
        if row < 0 or row >= len(self._sessions):
            self.delete_button.setEnabled(False)
            return
        session = self._sessions[row]
        blocked = session.id == self.protected_id
        self.delete_button.setEnabled(not blocked)
        self.delete_button.setToolTip(
            "Wait for the current reply before deleting this session."
            if blocked
            else "Remove this session, its transcript, and its notes."
        )
        self._note_items = build_history_items(
            [],
            self.db.list_summaries(session.id),
            self.db.list_prompts(session.id),
        )
        summaries = sum(1 for item in self._note_items if item.kind == "summary")
        prompts = sum(1 for item in self._note_items if item.kind == "prompt")

        def counted(count: int, word: str) -> str:
            return f"{count} {word}" + ("" if count == 1 else "s")

        self.detail.setText(
            f"“{session.title}”  ·  {session.status}  ·  "
            f"{counted(summaries, 'summary')}, {counted(prompts, 'prompt')}."
        )
        for item in self._note_items:
            when = item.created_at[11:16] if len(item.created_at) >= 16 else item.created_at
            preview = " ".join(item.content.split())
            if len(preview) > 90:
                preview = preview[:87] + "..."
            if item.kind == "summary":
                label = "Summary"
            elif item.actor in ACTOR_NAMES:
                label = f"Prompt · {ACTOR_NAMES[item.actor]}"
            else:
                label = "Prompt"
            self.notes.addItem(QListWidgetItem(f"{label}   {when}   {preview}"))
        if self._note_items:
            self.notes.setCurrentRow(0)

    def _delete_selected(self) -> None:
        row = self.sessions.currentRow()
        if row < 0 or row >= len(self._sessions):
            return
        session = self._sessions[row]
        if session.id == self.protected_id:
            self.detail.setText("Wait for the current reply before deleting this session.")
            return
        box = QMessageBox(self)
        box.setWindowTitle("Delete session")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(f"Delete “{session.title}”?")
        detail = "This removes the transcript, summaries, and prompts for that session."
        if session.id == self.current_id:
            detail += " This is the session open in the window."
        box.setInformativeText(detail)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        delete = box.addButton("Delete", QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() is not delete:
            return
        self._remove_session(session.id)

    def _remove_session(self, session_id: str) -> None:
        index = next((i for i, session in enumerate(self._sessions) if session.id == session_id), -1)
        if index < 0:
            return
        if not self.db.delete_session(session_id):
            self.detail.setText("That session is already gone.")
            self._load(self.current_id)
            return
        self.deleted_ids.append(session_id)
        if self.current_id == session_id:
            self.current_id = None
        remaining = [session.id for session in self._sessions if session.id != session_id]
        next_id = remaining[min(index, len(remaining) - 1)] if remaining else None
        self._load(next_id)

    def _note_picked(self, row: int) -> None:
        self.view_button.setEnabled(0 <= row < len(self._note_items))

    def _view(self) -> None:
        row = self.notes.currentRow()
        if row < 0 or row >= len(self._note_items):
            return
        item = self._note_items[row]
        title = "Summary" if item.kind == "summary" else "Prompt"
        dialog = NoteDialog(
            title,
            f"{title} stored on this session.",
            item.content,
            seed_button_label(item.kind),
            self,
        )
        if dialog.exec() and dialog.seed:
            self.seed_item = item
            self.accept()
