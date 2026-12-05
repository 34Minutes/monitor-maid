"""Main window: transcript on the left, wrapper history and input lanes on the right."""

from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QTextCursor, QTextDocument
from PyQt6.QtPrintSupport import QPrintDialog, QPrinter
from PyQt6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from monitor_maid.agents import SESSION_BACKENDS
from monitor_maid.gemini_build import (
    GeminiBuildError,
    gemini_available,
)
from monitor_maid.gemini_build import delete_session as delete_gemini_session
from monitor_maid.gemini_build import export_session as export_gemini_session
from monitor_maid.gemini_build import list_sessions as list_gemini_sessions
from monitor_maid.claude_build import (
    ClaudeBuildError,
    delete_session as delete_claude_session,
    export_session as export_claude_session,
    list_sessions as list_claude_sessions,
)
from monitor_maid.config import Settings
from monitor_maid.grok_build import (
    GrokBuildConfig,
    GrokBuildError,
    delete_session,
    export_session,
    grok_available,
    list_models as list_grok_models,
    list_sessions as list_grok_sessions,
    load_config,
    save_config,
)
from monitor_maid.context import build_history_items, link_history
from monitor_maid.db import Database
from monitor_maid.export import selection_to_markdown, session_to_html, session_to_markdown, session_to_plaintext
from monitor_maid.models import MODE_LABELS, HistoryItem
from monitor_maid.ollama_client import OllamaClient, OllamaError, apply_model_switch, same_model
from monitor_maid.orchestrator import Orchestrator
from monitor_maid.paths import process_log_dir
from monitor_maid.registry import RegisteredModel, build_registry, model_by_key
from monitor_maid.ui.agent_dialog import AgentResumeDialog, WrapperSessionDialog
from monitor_maid.ui.command_log import CommandLog
from monitor_maid.ui.composer import Composer, LaneBinding
from monitor_maid.ui.dialogs import (
    AskDialog,
    EndSessionDialog,
    NoteDialog,
    NotesBrowser,
    RecoveryDialog,
    SeedModelDialog,
    SettingsDialog,
    model_choices,
    seed_button_label,
)
from monitor_maid.ui.history_panel import HistoryPanel
from monitor_maid.ui.model_session_dialog import ModelSessionDialog
from monitor_maid.ui.session_details import SessionDetails
from monitor_maid.ui.hooks import WindowHooks
from monitor_maid.ui.transcript import ChatSearchBar, TranscriptView


class MainWindow(QMainWindow):
    _models_listed = pyqtSignal(int, str)
    _model_switch_done = pyqtSignal(int, str)
    _grok_job_done = pyqtSignal(str, bool)

    def __init__(self, db: Database):
        super().__init__()
        self.db = db
        self.setWindowTitle("Monitor Maid")
        self.resize(1240, 800)
        self._quit_done = False
        self._quitting = False
        self._loading = False
        self._seed_after_new: list[HistoryItem] | None = None
        self._seed_model: str | None = None
        self._seed_folder: str | None = None
        self._model_names: list[str] = []
        self._grok_model_names: list[str] = []
        self._registry: list[RegisteredModel] = []
        self._lane_owner = ""
        self._follow_lane = 0
        self._model_names_pending = False
        self._model_popup_combo = None
        self._model_list_gen = 0
        self._model_applied = False
        self._active_model = ""
        self._switch_gen = 0
        self._switch_reported = 0
        self._switch_lock = threading.Lock()
        self._grok_connected = False
        self._forget_on_delete = ""
        self._link_lock = False
        self._ollama_down = False
        self._ollama_watch = QTimer(self)
        self._ollama_watch.setInterval(1500)
        self._ollama_watch.timeout.connect(self._recheck_ollama)
        self._turn_to_key: dict[str, str] = {}
        self._key_to_turn: dict[str, str] = {}
        self.hooks = WindowHooks(lambda: self)
        self.orchestrator = Orchestrator(
            db,
            self.hooks,
            cwd=os.getcwd(),
            process_log_dir=process_log_dir(),
        )
        self._build()
        self._wire()
        QTimer.singleShot(0, self._startup)

    @property
    def model_combo(self):
        """First lane's model menu. Models are chosen per box, not on the toolbar."""
        return self.composer.lanes[0].model

    def _build(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 10, 10, 6)
        root.setSpacing(8)

        strip = QFrame()
        strip.setObjectName("strip")
        strip_layout = QVBoxLayout(strip)
        strip_layout.setContentsMargins(8, 8, 8, 8)
        row1 = QHBoxLayout()
        self.session_combo = QComboBox()
        self.session_combo.setObjectName("sessionCombo")
        self.session_combo.setMinimumWidth(260)
        self.session_combo.setToolTip(
            "Wrapper session. The history above the inputs belongs to this name."
        )
        self.rename_button = QPushButton("Rename")
        self.rename_button.setObjectName("renameSession")
        self.rename_button.setToolTip("Give this wrapper session a name. A name you set is kept.")
        self.details_button = QPushButton("Details")
        self.details_button.setObjectName("sessionDetailsButton")
        self.details_button.setToolTip(
            "Working folder and the other details of this wrapper session. Every model shares them."
        )
        self.settings_button = QPushButton("Settings")
        session_label = QLabel("Session")
        session_label.setObjectName("sessionLabel")
        row1.addWidget(session_label)
        row1.addWidget(self.session_combo, 1)
        row1.addWidget(self.rename_button)
        row1.addWidget(self.details_button)
        row1.addWidget(self.settings_button)
        row2 = QHBoxLayout()
        self.exec_mode = QComboBox()
        self.exec_limit = QSpinBox()
        self.exec_limit.setRange(0, 100)
        self.relay_mode = QComboBox()
        self.relay_limit = QSpinBox()
        self.relay_limit.setRange(0, 100)
        self.relay_limit.setToolTip(
            "Hand-offs for one message you send. A hand-off is any delivery from one "
            "model to another: a maid-to task, host results sent back to the model "
            "that asked for them, or an outcome returned to the sender. "
            "Change this while a chain is running and the next hand-off uses the new number."
        )
        self.relay_mode.setToolTip(
            "Manual asks before every hand-off. Auto up to N runs N hand-offs, then asks. "
            "Fully automatic stops after 25."
        )
        for mode, label in MODE_LABELS.items():
            self.exec_mode.addItem(label, mode)
            self.relay_mode.addItem(label, mode)
        self.export_button = QPushButton("Export")
        self.print_button = QPushButton("Print")
        self.retry_button = QPushButton("Retry")
        self.used_label = QLabel("")
        self.used_label.setObjectName("muted")
        row2.addWidget(QLabel("Run"))
        row2.addWidget(self.exec_mode)
        row2.addWidget(QLabel("N"))
        row2.addWidget(self.exec_limit)
        row2.addWidget(QLabel("Hand-offs"))
        row2.addWidget(self.relay_mode)
        row2.addWidget(QLabel("N"))
        row2.addWidget(self.relay_limit)
        row2.addWidget(self.used_label)
        row2.addStretch(1)
        row2.addWidget(self.export_button)
        row2.addWidget(self.print_button)
        row2.addWidget(self.retry_button)
        strip_layout.addLayout(row1)
        strip_layout.addLayout(row2)
        root.addWidget(strip)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("mainSplit")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        legend = QFrame()
        legend.setObjectName("legend")
        legend_row = QHBoxLayout(legend)
        legend_row.setContentsMargins(8, 4, 8, 4)
        for object_name, text in (
            ("dotUser", "● You"),
            ("dotLocal", "● Local model"),
            ("dotGrok", "● Grok (hidden from local)"),
            ("dotClaude", "● Claude (hidden from local)"),
            ("dotGemini", "● Gemini (hidden from local)"),
            ("dotHost", "● Host"),
        ):
            dot = QLabel(text)
            dot.setObjectName(object_name)
            legend_row.addWidget(dot)
        legend_row.addStretch(1)
        self.chat_search = ChatSearchBar()
        self.transcript = TranscriptView()
        self.closed_banner = QLabel("This session is closed.")
        self.closed_banner.setObjectName("warning")
        self.pending_label = QLabel("")
        self.pending_label.setObjectName("muted")
        self.pending_label.setWordWrap(True)
        self.ollama_hint = QLabel("")
        self.ollama_hint.setObjectName("warning")
        self.ollama_hint.setWordWrap(True)
        self.ollama_hint.hide()
        self.composer = Composer()
        self.composer.set_enter_submits(self.db.get_setting("enter_submits", "1") != "0")
        left_layout.addWidget(legend)
        left_layout.addWidget(self.chat_search)
        left_layout.addWidget(self.transcript, 1)
        self.history = HistoryPanel()
        self.commands = CommandLog()
        self.session_details = SessionDetails()
        tabs = QTabWidget()
        tabs.setObjectName("sideTabs")
        tabs.addTab(self.history, "History")
        tabs.addTab(self.commands, "Commands")
        tabs.addTab(self.session_details, "Details")
        self.side_tabs = tabs
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(tabs, 1)
        right_layout.addWidget(self.closed_banner)
        right_layout.addWidget(self.ollama_hint)
        right_layout.addWidget(self.pending_label)
        right_layout.addWidget(self.composer)
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

        status = QStatusBar()
        self.setStatusBar(status)
        self.status_label = QLabel("Ready")
        self.ollama_label = QLabel("Ollama: …")
        self.queue_label = QLabel("Queue: 0")
        status.addWidget(self.status_label, 1)
        status.addPermanentWidget(self.queue_label)
        status.addPermanentWidget(self.ollama_label)

        self.progress = QProgressDialog("Ending the session…", "Skip summary", 0, 0, self)
        self.progress.setWindowTitle("Monitor Maid")
        self.progress.setMinimumDuration(0)
        self.progress.setAutoClose(False)
        self.progress.setAutoReset(False)
        self.progress.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.progress.setMinimumDuration(86_400_000)
        self.progress.reset()
        self.progress.hide()
        self.closed_banner.hide()
        self._build_menus()
        self._fill_model_combo()

    def _build_menus(self) -> None:
        menu = self.menuBar().addMenu("Session")
        self.act_rename = QAction("Rename session…", self)
        self.act_rename.setObjectName("renameSessionAction")
        self.act_create_summary = QAction("Create summary", self)
        self.act_create_summary.setObjectName("createSummary")
        self.act_create_prompt = QAction("Create prompt", self)
        self.act_create_prompt.setObjectName("createPrompt")
        self.act_create_prompt_grok = QAction("Create prompt with Grok", self)
        self.act_create_prompt_grok.setObjectName("createPromptGrok")
        self.act_browse = QAction("Browse sessions…", self)
        self.act_browse.setObjectName("browseNotes")
        self.act_view_summary = QAction("View summary", self)
        self.act_view_summary.setObjectName("viewSummary")
        self.act_view_prompt = QAction("View prompt", self)
        self.act_view_prompt.setObjectName("viewPrompt")
        self.act_from_checked = QAction("New session from checked items", self)
        self.act_from_checked.setObjectName("newFromChecked")
        menu.addAction(self.act_rename)
        menu.addSeparator()
        menu.addAction(self.act_create_summary)
        menu.addAction(self.act_create_prompt)
        menu.addAction(self.act_create_prompt_grok)
        menu.addSeparator()
        menu.addAction(self.act_browse)
        menu.addAction(self.act_view_summary)
        menu.addAction(self.act_view_prompt)
        menu.addSeparator()
        menu.addAction(self.act_from_checked)
        menu.addSeparator()
        self.act_new = QAction("New session…", self)
        self.act_new.setObjectName("newSession")
        self.act_end = QAction("End session", self)
        self.act_end.setObjectName("endSession")
        self.act_reopen = QAction("Reopen session", self)
        self.act_reopen.setObjectName("reopenSession")
        menu.addAction(self.act_new)
        menu.addAction(self.act_reopen)
        menu.addAction(self.act_end)

    def _wire(self) -> None:
        orch = self.orchestrator
        orch.transcript_changed.connect(self._reload_transcript)
        orch.sessions_changed.connect(self._reload_sessions)
        orch.session_changed.connect(self._reload_session_controls)
        orch.commands_changed.connect(self._reload_commands)
        orch.status_message.connect(self.status_label.setText)
        orch.queue_depth.connect(lambda n: self.queue_label.setText(f"Queue: {n}"))
        orch.pending_changed.connect(self._show_pending)
        orch.ollama_status.connect(self._show_ollama)
        orch.busy_changed.connect(self._show_busy)
        orch.accepting_changed.connect(self._apply_accepting)
        orch.shutdown_active.connect(self._show_shutdown)
        orch.shutdown_progress.connect(self.progress.setLabelText)
        orch.grok_live.connect(self.transcript.set_live)
        orch.follow_up.connect(self._offer_follow_up)
        orch.agent_bound.connect(self._on_agent_bound)
        self._grok_job_done.connect(self._on_grok_job)
        self._models_listed.connect(self._on_models_listed, Qt.ConnectionType.QueuedConnection)
        self._model_switch_done.connect(
            self._on_model_switch,
            Qt.ConnectionType.QueuedConnection,
        )
        self.session_combo.currentIndexChanged.connect(self._session_picked)
        self.rename_button.clicked.connect(self._rename_session)
        self.details_button.clicked.connect(self._show_session_details)
        self.session_details.change_folder.connect(self._change_wrapper_folder)
        self.act_rename.triggered.connect(self._rename_session)
        self.act_new.triggered.connect(self._new_session)
        self.act_end.triggered.connect(self._end_session)
        self.act_reopen.triggered.connect(self.orchestrator.reopen_current)
        self.settings_button.clicked.connect(self._open_settings)
        self.exec_mode.currentIndexChanged.connect(self._mode_changed)
        self.exec_limit.valueChanged.connect(self._mode_changed)
        self.relay_mode.currentIndexChanged.connect(self._relay_changed)
        self.relay_limit.valueChanged.connect(self._relay_changed)
        self.export_button.clicked.connect(self._export)
        self.print_button.clicked.connect(self._print)
        self.retry_button.clicked.connect(self._retry)
        self.composer.sent.connect(self._send_lane)
        self.composer.action.connect(self._lane_action)
        self.composer.model_changed.connect(self._lane_model_changed)
        self.composer.lane_close.connect(self._close_extra_lane)
        self.composer.enter_mode_changed.connect(self._save_enter_mode)
        self.composer.session_name_changed.connect(self._apply_wrapper_name)
        self.history.ask_local.clicked.connect(self._ask_local)
        self.history.new_from_checked.connect(self._new_from_checked)
        self.history.view_item.connect(self._view_history_item)
        self.history.item_activated.connect(self._sync_chat_to_item)
        self.history.rebuilt.connect(self._resync_history)
        self.chat_search.query_changed.connect(self.transcript.set_query)
        self.chat_search.step_requested.connect(self.transcript.step_match)
        self.transcript.matches_changed.connect(self.chat_search.set_match_status)
        self.transcript.centered_turn.connect(self._sync_history_to_turn)
        self.act_create_summary.triggered.connect(self._create_summary)
        self.act_create_prompt.triggered.connect(self._create_prompt)
        self.act_create_prompt_grok.triggered.connect(self._create_prompt_grok)
        self.act_browse.triggered.connect(self._browse_notes)
        self.act_view_summary.triggered.connect(lambda: self._view_latest("summary"))
        self.act_view_prompt.triggered.connect(lambda: self._view_latest("prompt"))
        self.act_from_checked.triggered.connect(self._new_from_checked)
        self.progress.canceled.connect(self.orchestrator.cancel_shutdown)

    def _startup(self) -> None:
        crashed, sid = self.db.crash_marker()
        self.db.set_running(True, sid)
        if crashed and sid:
            session = self.db.get_session(sid)
            if session and session.status in {"open", "closing"}:
                dialog = RecoveryDialog(session.title, session.status, self)
                dialog.exec()
                if dialog.choice == "resume":
                    if session.status == "closing":
                        self.db.reopen_session(sid)
                    self.orchestrator.select_session(sid)
                    self.orchestrator.check_ollama()
                    self._refresh_model_list()
                    return
                if dialog.choice == "summarise":
                    self.orchestrator.select_session(sid)
                    self.orchestrator.request_end(self._after_recovery, session_id=sid)
                    self.orchestrator.check_ollama()
                    self._refresh_model_list()
                    return
                self.orchestrator.abandon(sid)
        self._reload_sessions()
        self._reload_session_controls()
        self.orchestrator.check_ollama()
        self._refresh_model_list()

    def _after_recovery(self) -> None:
        self.orchestrator.accepting = True
        self.orchestrator.accepting_changed.emit(True)
        self._reload_session_controls()

    def _reload_sessions(self) -> None:
        current = self.orchestrator.session_id
        self._loading = True
        self.session_combo.blockSignals(True)
        self.session_combo.clear()
        for session in self.db.list_sessions():
            label = f"{session.title}  ({session.status})"
            self.session_combo.addItem(label, session.id)
        if current:
            index = self.session_combo.findData(current)
            if index >= 0:
                self.session_combo.setCurrentIndex(index)
        else:
            self.session_combo.setCurrentIndex(-1)
        self.session_combo.blockSignals(False)
        self._loading = False
        if not current:
            self._show_pending_wrapper_name(" ".join(self.composer.session_name().split()))

    def _reload_session_controls(self) -> None:
        session = self.orchestrator.current()
        self._loading = True
        self._release_lanes_if_owner_changed()
        if session is None:
            self.act_reopen.setEnabled(False)
            self.act_end.setEnabled(False)
            self.closed_banner.hide()
            self.composer.set_input_enabled(True)
            self.used_label.setText("")
            self.setWindowTitle("Monitor Maid")
            self.status_label.setText(
                "No session is open. Choose a model, then start a session in the box."
            )
            self._loading = False
            self._apply_grok_gate()
            self._reload_transcript()
            self._reload_commands()
            self._reload_details()
            return
        self.exec_mode.setCurrentIndex(max(0, self.exec_mode.findData(session.execution_mode)))
        self.exec_limit.setValue(session.auto_limit)
        self.relay_mode.setCurrentIndex(max(0, self.relay_mode.findData(session.route_mode)))
        self.relay_limit.setValue(session.route_limit)
        closed = session.status != "open"
        self.closed_banner.setVisible(closed)
        self.act_reopen.setEnabled(closed)
        self.act_end.setEnabled(session.status == "open")
        can_type = session.status == "open" and self.orchestrator.accepting
        self.composer.set_input_enabled(can_type)
        self.used_label.setText(
            f"auto {session.auto_used}/{session.auto_limit}   "
            f"hand-offs {session.route_used}/{session.route_limit}"
        )
        model = session.ollama_model or Settings.load(self.db).ollama_model
        self._fill_model_combo(model)
        self.setWindowTitle(f"Monitor Maid — {session.title}")
        self.composer.set_session_name(session.title)
        if self._switch_gen == self._switch_reported:
            self.status_label.setText(f"{session.title}  ·  {session.status}")
        self._loading = False
        self._apply_grok_gate()
        self._reload_transcript()
        self._reload_commands()
        self._reload_details()
        self._consider_model_switch(model)

    def _release_lanes_if_owner_changed(self) -> None:
        """A different wrapper session does not keep another session's model bindings."""
        owner = self.orchestrator.session_id or ""
        if owner == self._lane_owner:
            return
        self._lane_owner = owner
        for lane in self.composer.lanes:
            lane.binding = LaneBinding()
            lane.show_handle("")
        if owner:
            self._restore_lanes(owner)

    def _restore_lanes(self, sid: str) -> None:
        """Put the agents this session used back into the boxes, oldest first.

        An agent counts as used when it has turns or a CLI session to resume.
        A new session has none, so the model a person just chose in a box
        stays as it is. Boxes are added up to the limit; agents past it stay
        stored, and hand-offs to them still work.
        """
        session = self.db.get_session(sid)
        if session is None:
            return
        spoken = {turn.agent for turn in self.db.list_turns(sid) if turn.agent}
        agents = [
            agent
            for agent in self.db.list_agents(sid)
            if agent.handle in spoken or agent.external_id or agent.pending_id
        ]
        if not agents:
            return
        if not self._registry:
            self._registry = self._registered_models(session.ollama_model or None)
            self.composer.set_models(self._registry)
        for index, agent in enumerate(agents):
            if index >= len(self.composer.lanes) and self.composer.add_lane() is None:
                break
            lane = self.composer.lanes[index]
            model_name = agent.model
            if agent.backend == "ollama" and not model_name:
                model_name = session.ollama_model or Settings.load(self.db).ollama_model
            key = f"{agent.backend}:{model_name}"
            lane.binding = LaneBinding(
                started=True,
                bound=bool(agent.external_id),
                session_id=agent.external_id,
                pending_session_id="" if agent.external_id else agent.pending_id,
                always_approve=agent.always_approve,
                model_key=key,
                handle=agent.handle,
            )
            self.composer.show_model(index, key)
            lane.show_handle(agent.handle)

    def _reload_transcript(self) -> None:
        session = self.orchestrator.current()
        if session is None:
            self._turn_to_key = {}
            self._key_to_turn = {}
            self.transcript.set_turns([])
            self.history.set_items([])
            return
        turns = self.db.list_turns(session.id)
        items = build_history_items(
            turns,
            self.db.list_summaries(session.id),
            self.db.list_prompts(session.id),
        )
        self._turn_to_key, self._key_to_turn = link_history(turns, items)
        self.transcript.set_turns(turns)
        self.history.set_items(items)

    def _sync_history_to_turn(self, turn_id: str) -> None:
        """Center the history row for the turn in the middle of the chat."""
        if self._link_lock:
            return
        key = self._history_key_near(turn_id)
        if not key:
            return
        # Selecting the row must not be treated as a click back into the chat.
        self._link_lock = True
        try:
            self.history.scroll_to_key(key)
        finally:
            self._link_lock = False

    def _sync_chat_to_item(self, item: object) -> None:
        """Center the chat bubble for a history row the person clicked."""
        if self._link_lock or not isinstance(item, HistoryItem):
            return
        turn_id = self._key_to_turn.get(item.key)
        if not turn_id:
            return
        self._link_lock = True
        try:
            self.transcript.scroll_to_turn(turn_id)
        finally:
            self._link_lock = False

    def _resync_history(self) -> None:
        turn_id = self.transcript.center_turn_id()
        if turn_id:
            self._sync_history_to_turn(turn_id)

    def _history_key_near(self, turn_id: str) -> str | None:
        """History key for this turn, or the nearest visible row if it is filtered out."""
        ids = self.transcript.turn_ids()
        try:
            origin = ids.index(turn_id)
        except ValueError:
            return None
        order = [origin]
        for step in range(1, len(ids)):
            if origin - step >= 0:
                order.append(origin - step)
            if origin + step < len(ids):
                order.append(origin + step)
        for index in order:
            key = self._turn_to_key.get(ids[index])
            if key and self.history.row_for_key(key) >= 0:
                return key
        return None

    def _reload_commands(self) -> None:
        session = self.orchestrator.current()
        if session is None:
            self.commands.set_records([])
            return
        self.commands.set_records(self.db.list_commands(session.id))

    def _registered_models(self, current: str | None = None) -> list[RegisteredModel]:
        if current is None:
            session = self.orchestrator.current()
            if session and session.ollama_model:
                current = session.ollama_model
            else:
                current = Settings.load(self.db).ollama_model
        _chosen, names = model_choices(current or "", self._model_names)
        return build_registry(names, self._grok_model_names)

    def _fill_model_combo(self, current: str | None = None) -> None:
        self._registry = self._registered_models(current)
        self.composer.set_models(self._registry)

    def _model_popup_open(self) -> bool:
        # view().isVisible() stays false while the menu is open, so a refill
        # used to clear() the second box and throw away the model it picked.
        combo = self._model_popup_combo
        return combo is not None

    def _refresh_model_list(self) -> None:
        """Ask Ollama and Grok for the models they can run."""
        self._model_list_gen += 1
        generation = self._model_list_gen
        url = Settings.load(self.db).ollama_url

        def work() -> None:
            lines = ["OK"]
            try:
                names = OllamaClient(url).list_models()
                lines.extend(f"OLLAMA\t{name}" for name in names)
            except OllamaError as exc:
                lines.append("OLLAMA_ERROR\t" + str(exc))
            except Exception as exc:  # noqa: BLE001 — the list is optional
                lines.append("OLLAMA_ERROR\t" + str(exc))
            # Show Ollama before `grok models` returns. That command can be slow.
            try:
                self._models_listed.emit(generation, "\n".join(lines))
            except RuntimeError:
                return
            if not grok_available():
                return
            try:
                lines.extend(f"GROK\t{name}" for name in list_grok_models())
            except GrokBuildError as exc:
                lines.append("GROK_ERROR\t" + str(exc))
            except Exception as exc:  # noqa: BLE001 — Grok stays as the default entry
                lines.append("GROK_ERROR\t" + str(exc))
            try:
                self._models_listed.emit(generation, "\n".join(lines))
            except RuntimeError:
                return

        threading.Thread(target=work, name="monitor-maid-models", daemon=True).start()

    def _on_models_listed(self, generation: int, payload: str) -> None:
        if generation != self._model_list_gen or self._quitting or self._quit_done:
            return
        ollama: list[str] = []
        grok: list[str] = []
        ollama_error = ""
        for line in payload.splitlines():
            if line.startswith("OLLAMA\t"):
                name = line.split("\t", 1)[1].strip()
                if name:
                    ollama.append(name)
            elif line.startswith("GROK\t"):
                name = line.split("\t", 1)[1].strip()
                if name:
                    grok.append(name)
            elif line.startswith("OLLAMA_ERROR\t"):
                ollama_error = line.split("\t", 1)[1]
        if ollama:
            self._model_names = ollama
        if grok:
            self._grok_model_names = grok
        if self._model_popup_open():
            self._model_names_pending = True
            return
        self._fill_model_combo()
        if ollama_error and not self._model_names and self.composer.lanes:
            self.composer.lanes[0].model.setToolTip(ollama_error)

    def _lane_model_changed(self, index: int, key: str) -> None:
        if self._loading:
            return
        model = model_by_key(self._registry, key)
        if model is None:
            return
        lane = self.composer.lanes[index] if 0 <= index < len(self.composer.lanes) else None
        if lane is None:
            return
        # A started box keeps sending. The next Enter goes to the model now shown.
        if lane.binding.started and lane.binding.model_key and lane.binding.model_key != key:
            if not self._arm_lane(index, model):
                return
            self.status_label.setText(
                f"This box now sends to {model.label}. Enter submits. "
                "The name and folder stay on the wrapper."
            )
            return
        if model.backend != "ollama":
            return
        session = self.orchestrator.current()
        if session is None or session.status != "open":
            return
        self.orchestrator.set_ollama_model(model.model)

    def _model_activated(self, index: int) -> None:
        """Compatibility for tests that pick a row in the first lane's model menu."""
        combo = self.composer.lanes[0].model
        if index < 0 or index >= combo.count():
            return
        if combo.currentIndex() != index:
            combo.setCurrentIndex(index)
            return
        self._lane_model_changed(0, str(combo.itemData(index) or ""))

    def _consider_model_switch(self, model: str) -> None:
        if not model:
            return
        if not self._model_applied:
            self._model_applied = True
            self._active_model = model
            return
        if same_model(model, self._active_model):
            self._active_model = model
            return
        previous = self._active_model
        self._active_model = model
        self._begin_model_switch(model, previous)

    def _begin_model_switch(self, target: str, previous: str | None) -> None:
        self._switch_gen += 1
        generation = self._switch_gen
        settings = Settings.load(self.db)
        url, num_ctx = settings.ollama_url, settings.ollama_num_ctx
        self.status_label.setText(f"Stopping other models and starting {target}…")

        def work() -> None:
            try:
                with self._switch_lock:
                    if generation != self._switch_gen:
                        return
                    apply_model_switch(OllamaClient(url, num_ctx), target, previous)
                message = f"{target} is loaded."
            except Exception as exc:  # noqa: BLE001 — the status line is the report
                message = str(exc) or "The model could not be changed."
            try:
                self._model_switch_done.emit(generation, message)
            except RuntimeError:
                return

        threading.Thread(target=work, name="monitor-maid-model", daemon=True).start()

    def _on_model_switch(self, generation: int, message: str) -> None:
        if generation != self._switch_gen or self._quitting or self._quit_done:
            return
        self._switch_reported = generation
        self.status_label.setText(message)

    def _ask_seed_model(self) -> tuple[str, str] | None:
        session = self.orchestrator.current()
        current = ""
        if session and session.ollama_model:
            current = session.ollama_model
        else:
            current = Settings.load(self.db).ollama_model
        dialog = SeedModelDialog(
            self._model_names,
            current,
            self,
            folder=self._default_local_folder(),
        )
        if not dialog.exec():
            return None
        if not dialog.choice or not dialog.folder_choice:
            return None
        return dialog.choice, dialog.folder_choice

    def _default_local_folder(self) -> str:
        saved = self.db.get_setting("last_local_cwd", "").strip()
        if saved and Path(saved).is_dir():
            return saved
        return str(Path.home())

    def _remember_folder(self, folder: str) -> None:
        if folder:
            self.db.set_setting("last_local_cwd", folder)

    def _session_picked(self) -> None:
        if self._loading:
            return
        sid = self.session_combo.currentData()
        if sid and sid != "__pending__" and sid != self.orchestrator.session_id:
            self.orchestrator.select_session(str(sid))

    def _rename_session(self) -> None:
        session = self.orchestrator.current()
        if session is None:
            self.status_label.setText("Open a session first.")
            return
        text, ok = QInputDialog.getText(
            self,
            "Rename session",
            "Name for this session:",
            QLineEdit.EchoMode.Normal,
            session.title,
        )
        if ok:
            self.orchestrator.rename_session(text)

    def _new_session(self) -> None:
        session = self.orchestrator.current()
        if session and session.status == "open":
            turns = self.db.list_turns(session.id)
            if not turns:
                self.composer.local_edit.setFocus()
                return
            box = QMessageBox(self)
            box.setWindowTitle("New session")
            box.setText("This session is still open.")
            leave = box.addButton("Leave it open", QMessageBox.ButtonRole.AcceptRole)
            end_first = box.addButton("End it first", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked is end_first:
                self.orchestrator.request_end(self._end_then_new)
                return
            if clicked is not leave:
                return
        self._open_local_session()

    def _end_then_new(self) -> None:
        self.orchestrator.accepting = True
        self.orchestrator.accepting_changed.emit(True)
        self._open_local_session()

    def _open_local_session(self) -> None:
        dialog = self._ask_wrapper_session()
        if dialog is None:
            return
        self._remember_folder(dialog.choice_folder)
        self.orchestrator.new_session(cwd=dialog.choice_folder, title=dialog.choice_name)
        self.composer.focus_lane(0)

    def _create_summary(self) -> None:
        self.orchestrator.request_summary()

    def _save_enter_mode(self, enabled: bool) -> None:
        self.db.set_setting("enter_submits", "1" if enabled else "0")

    def _create_prompt(self) -> None:
        self.orchestrator.request_prompt("local_llm")

    def _create_prompt_grok(self) -> None:
        lane = self._grok_lane()
        if lane is None or not (lane.binding.bound or lane.binding.pending_session_id):
            self.status_label.setText("Start or resume Grok in a box first.")
            return
        model = self.composer.model_at(lane.index)
        if model is None:
            return
        self._save_grok_config(lane, model.model)
        self.orchestrator.request_prompt("grok")

    def _browse_notes(self) -> None:
        protected = None
        if self.orchestrator.busy or not self.orchestrator.accepting:
            protected = self.orchestrator.session_id
        dialog = NotesBrowser(
            self.db,
            self,
            current_id=self.orchestrator.session_id,
            protected_id=protected,
        )
        accepted = bool(dialog.exec())
        self._apply_deleted_sessions(dialog.deleted_ids)
        if accepted and dialog.seed_item is not None:
            self._start_from_items([dialog.seed_item])

    def _apply_deleted_sessions(self, ids: list[str]) -> None:
        if not ids:
            return
        if self.orchestrator.session_id in ids:
            self.orchestrator.session_id = None
            sessions = self.db.list_sessions()
            if sessions:
                self.orchestrator.select_session(sessions[0].id)
            else:
                self.orchestrator.clear_session()
            return
        self._reload_sessions()

    def _view_latest(self, kind: str) -> None:
        session = self.orchestrator.current()
        if session is None:
            QMessageBox.information(self, "History", "Open a session first.")
            return
        items = [
            item
            for item in build_history_items(
                [],
                self.db.list_summaries(session.id),
                self.db.list_prompts(session.id),
            )
            if item.kind == kind
        ]
        title = "Summary" if kind == "summary" else "Prompt"
        if not items:
            QMessageBox.information(self, title, f"This session has no {kind} yet.")
            return
        if kind == "prompt":
            body = "\n\n".join(item.content for item in items)
            label = (
                "Start a new session with this prompt"
                if len(items) == 1
                else "Start a new session with these prompts"
            )
            heading = (
                "Prompt stored in this session."
                if len(items) == 1
                else f"{len(items)} prompts stored in this session."
            )
            self._show_notes(
                items,
                title="Prompt" if len(items) == 1 else "Prompts",
                heading=heading,
                body=body,
                seed_label=label,
            )
            return
        heading = "Latest summary in this session."
        if len(items) > 1:
            heading = (
                f"Latest of {len(items)} summaries in this session. "
                "Browse sessions to see the earlier ones."
            )
        self._show_note(items[-1], heading=heading)

    def _view_history_item(self, item: object) -> None:
        if not isinstance(item, HistoryItem):
            return
        title = "Summary" if item.kind == "summary" else "Prompt"
        self._show_note(item, heading=f"{title} from this session.")

    def _show_note(self, item: HistoryItem, *, heading: str) -> None:
        title = "Summary" if item.kind == "summary" else "Prompt"
        self._show_notes(
            [item],
            title=title,
            heading=heading,
            body=item.content,
            seed_label=seed_button_label(item.kind),
        )

    def _show_notes(
        self,
        items: list[HistoryItem],
        *,
        title: str,
        heading: str,
        body: str,
        seed_label: str,
    ) -> None:
        dialog = NoteDialog(title, heading, body, seed_label, self)
        if dialog.exec() and dialog.seed:
            self._start_from_items(items)

    def _new_from_checked(self) -> None:
        items = self.history.checked_items()
        if not items:
            QMessageBox.information(
                self,
                "History",
                "Tick at least one history row. The chosen rows are placed in the input box of a new session.",
            )
            return
        self._start_from_items(items)

    def _start_from_items(self, items: list[HistoryItem]) -> None:
        if self.orchestrator.busy or not self.orchestrator.accepting:
            self.status_label.setText("Wait for the current reply before starting a new session.")
            return
        chosen = self._ask_seed_model()
        if not chosen:
            return
        model, folder = chosen
        held = list(items)
        session = self.orchestrator.current()
        if session and session.status == "open" and self.db.list_turns(session.id):
            box = QMessageBox(self)
            box.setWindowTitle("New session")
            box.setText(
                "This session is still open. A new session will start with what you chose in the input box."
            )
            leave = box.addButton("Leave it open", QMessageBox.ButtonRole.AcceptRole)
            end_first = box.addButton("End it first", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked is end_first:
                self._seed_after_new = held
                self._seed_model = model
                self._seed_folder = folder
                self.orchestrator.request_end(self._end_then_seed)
                return
            if clicked is not leave:
                return
        self._plant_in_fresh_session(held, model, folder)

    def _end_then_seed(self) -> None:
        self.orchestrator.accepting = True
        self.orchestrator.accepting_changed.emit(True)
        items = self._seed_after_new or []
        model = self._seed_model
        folder = self._seed_folder
        self._seed_after_new = None
        self._seed_model = None
        self._seed_folder = None
        self._remember_folder(folder or "")
        self.orchestrator.new_session(ollama_model=model, cwd=folder)
        self._put_selection_in_input(items)

    def _plant_in_fresh_session(self, items: list[HistoryItem], model: str, folder: str) -> None:
        session = self.orchestrator.current()
        reuse = (
            session is not None
            and session.status == "open"
            and not self.db.list_turns(session.id)
        )
        self._remember_folder(folder)
        if reuse:
            if model and (session.ollama_model or "") != model:
                self.orchestrator.set_ollama_model(model)
            if folder:
                self.orchestrator.set_session_folder(folder)
        else:
            self.orchestrator.new_session(ollama_model=model, cwd=folder)
        self._put_selection_in_input(items)

    def _put_selection_in_input(self, items: list[HistoryItem]) -> None:
        """Place the chosen history in the local input. Nothing is sent yet."""
        text = self.orchestrator.selection_draft(items)
        if not text.strip():
            self.status_label.setText("Nothing from that selection is still stored.")
            return
        edit = self.composer.local_edit
        edit.setPlainText(text)
        cursor = edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        edit.setTextCursor(cursor)
        edit.setFocus()
        self.status_label.setText("The selection is in the input box. Edit it, then send.")

    def _end_session(self) -> None:
        session = self.orchestrator.current()
        if session is None or session.status != "open":
            return
        dialog = EndSessionDialog(self)
        dialog.exec()
        if dialog.choice == "yes":
            self.orchestrator.request_end(self._after_end)
        elif dialog.choice == "no":
            self.orchestrator.request_end(self._after_end, store_notes=False)

    def _after_end(self) -> None:
        self.orchestrator.accepting = True
        self.orchestrator.accepting_changed.emit(True)
        self._reload_session_controls()
        self._announce_grok_session()

    def _open_settings(self) -> None:
        dialog = SettingsDialog(self.db, self)
        if not dialog.exec():
            return
        settings = Settings.load(self.db)
        session = self.orchestrator.current()
        if session and session.status == "open":
            self.db.update_session(session.id, ollama_model=settings.ollama_model)
            self._reload_session_controls()
        self.orchestrator.check_ollama()

    def _mode_changed(self) -> None:
        if self._loading:
            return
        mode = self.exec_mode.currentData()
        if mode:
            self.orchestrator.set_execution_mode(str(mode), self.exec_limit.value())

    def _relay_changed(self) -> None:
        if self._loading:
            return
        mode = self.relay_mode.currentData()
        if mode:
            self.orchestrator.set_relay_mode(str(mode), self.relay_limit.value())

    def _send_lane(self, index: int, text: str) -> None:
        lane = self.composer.lanes[index]
        model = self.composer.model_at(index)
        session = self.orchestrator.current()
        if model is None or session is None or session.status != "open":
            self.status_label.setText(
                "Start or resume a session in this box first. "
                "History stays on the wrapper session."
            )
            self.composer.restore(index, text)
            return
        if not self._ready_to_send(index, model):
            self.composer.restore(index, text)
            return
        lane = self.composer.lanes[index]
        self._follow_lane = index
        handle = self._sync_agent(index)
        if handle is None or not self.orchestrator.send(handle, text):
            self.composer.restore(index, text)
            return
        if model.backend == "grok":
            self._save_grok_config(lane, model.model)

    def _lane_handle(self, index: int, model: RegisteredModel) -> str:
        """Keep this box's handle while the backend stays the same. Otherwise pick a free one."""
        lane = self.composer.lanes[index]
        current = lane.binding.handle
        if current:
            agent = self.orchestrator.agent(current)
            if agent is None or agent.backend == model.backend:
                return current
        taken = {
            other.binding.handle
            for other in self.composer.lanes
            if other is not lane and other.binding.handle
        }
        return self.orchestrator.free_handle(model.backend, taken)

    def _sync_agent(self, index: int) -> str | None:
        """Write this box's model and CLI session to its agent in the wrapper session."""
        lane = self.composer.lanes[index]
        model = self.composer.model_at(index)
        if model is None or self.orchestrator.current() is None:
            return None
        handle = self._lane_handle(index, model)
        binding = lane.binding
        if model.backend == "ollama":
            agent = self.orchestrator.ensure_agent(handle, "ollama", model.model)
        else:
            agent = self.orchestrator.ensure_agent(
                handle,
                model.backend,
                model.model,
                external_id=binding.session_id if binding.bound else "",
                pending_id="" if binding.bound else binding.pending_session_id,
                always_approve=binding.always_approve,
            )
        if agent is None:
            return None
        binding.handle = handle
        lane.show_handle(handle)
        return handle

    def _on_agent_bound(self, handle: str, session_id: str) -> None:
        """A routed hand-off can start a CLI session in a box that did not send."""
        for lane in self.composer.lanes:
            if lane.binding.handle != handle:
                continue
            lane.binding.started = True
            lane.binding.bound = True
            lane.binding.session_id = session_id
            lane.binding.pending_session_id = ""
        self._reload_details()

    def _selected(self):
        items = self.history.selected_items()
        if not items:
            QMessageBox.information(self, "History", "Select at least one item.")
            return None
        return items

    def _lane_action(self, index: int, name: str) -> None:
        if name == "start":
            self._start_lane(index)
        elif name == "resume":
            self._resume_lane(index)
        elif name == "end":
            self._end_lane(index)
        elif name == "interact":
            self._interact(index)
        elif name == "export":
            self._export_lane(index)
        elif name == "delete":
            self._delete_lane(index)
        elif name == "details":
            self._model_session_details(index)

    def _start_lane(self, index: int) -> None:
        model = self.composer.model_at(index)
        if model is None:
            self.status_label.setText("Choose a model first.")
            return
        if not self._ensure_wrapper_open():
            return
        missing = _missing_cli(model.backend)
        if missing:
            self.status_label.setText(missing)
            return
        lane = self.composer.lanes[index]
        session = self.orchestrator.current()
        assert session is not None
        if model.backend == "ollama":
            self.orchestrator.set_ollama_model(model.model)
            lane.binding = LaneBinding(started=True, model_key=model.key)
            self.status_label.setText(
                f"{model.label} is ready in this box. History stays on {session.title}."
            )
        else:
            pending = str(uuid.uuid4())
            lane.binding = LaneBinding(
                started=True,
                pending_session_id=pending,
                model_key=model.key,
            )
            if model.backend == "grok":
                self._save_grok_config(lane, model.model)
            self.status_label.setText(
                f"New {model.label} session on {session.title}. Type in this box and press Enter."
            )
        self._sync_agent(index)
        self.composer.focus_lane(index)
        self._reload_details()

    def _resume_lane(self, index: int) -> None:
        model = self.composer.model_at(index)
        if model is None:
            self.status_label.setText("Choose a model first.")
            return
        if model.backend == "ollama":
            session = self.orchestrator.current()
            if session is None:
                self.status_label.setText(
                    "Choose a wrapper session in the session list, then resume."
                )
                return
            if session.status != "open":
                self.orchestrator.reopen_current()
            self.orchestrator.set_ollama_model(model.model)
            self.composer.lanes[index].binding = LaneBinding(started=True, model_key=model.key)
            self._sync_agent(index)
            current = self.orchestrator.current()
            title = current.title if current else "this session"
            self.status_label.setText(
                f"{model.label} continues {title}. History stays on that session."
            )
            self.composer.focus_lane(index)
            self._reload_details()
            return
        missing = _missing_cli(model.backend)
        if missing:
            self.status_label.setText(missing)
            return
        if not self._ensure_wrapper_open():
            return
        session = self.orchestrator.current()
        assert session is not None
        directory = session.cwd or self._default_local_folder()
        if model.backend == "grok":
            loader = list_grok_sessions
            title = "Resume Grok"
        elif model.backend == "gemini":
            home = self.orchestrator.gemini_home()

            def loader(folder: str):
                return list_gemini_sessions(folder, home=home)

            title = "Resume Gemini"
        else:
            loader = list_claude_sessions
            title = "Resume Claude"
        dialog = AgentResumeDialog(
            title=title,
            directory=directory,
            loader=loader,
            parent=self,
            folder_locked=True,
        )
        if not dialog.exec():
            return
        lane = self.composer.lanes[index]
        lane.binding = LaneBinding(
            started=True,
            bound=True,
            session_id=dialog.choice_id,
            model_key=model.key,
        )
        if model.backend == "grok":
            self._save_grok_config(lane, model.model)
        self._sync_agent(index)
        self._grok_connected = model.backend == "grok"
        self.status_label.setText(
            f"Resumed {model.label}. Type in this box and press Enter. "
            f"History stays on {self.orchestrator.current().title}."
        )
        self.composer.focus_lane(index)
        self._reload_details()

    def _close_extra_lane(self, index: int) -> None:
        """Close a second or third box and end the model session that was in it."""
        if index <= 0 or index >= len(self.composer.lanes):
            return
        self._end_lane(index, closing_box=True)
        self.composer.remove_lane(index)
        if self._follow_lane >= len(self.composer.lanes):
            self._follow_lane = 0
        self.composer.focus_lane(0)
        self._reload_details()
        self.status_label.setText(
            "Closed that box and ended its model session. "
            "The wrapper session still holds the name, folder, and history."
        )

    def _model_session_details(self, index: int) -> None:
        lane = self.composer.lanes[index] if 0 <= index < len(self.composer.lanes) else None
        model = self.composer.model_at(index) if lane is not None else None
        if lane is None or model is None:
            return
        session = self.orchestrator.current()
        dialog = ModelSessionDialog(
            box=index + 1,
            name=self.composer.session_name(),
            folder=(session.cwd if session else "") or self._default_local_folder(),
            models=list(self._registry),
            model_key=lane.model_key(),
            status=self._model_session_status(lane, model),
            parent=self,
        )
        if not dialog.exec():
            return
        self._apply_model_session_details(
            index,
            name=dialog.choice_name,
            folder=dialog.choice_folder,
            model_key=dialog.choice_model_key,
        )

    def _model_session_status(self, lane, model) -> str:
        shared = "Name and folder are shared with the wrapper and the other boxes."
        if not lane.binding.started:
            return f"This model session has not been started.\n{shared}"
        if lane.binding.bound and lane.binding.session_id:
            return (
                f"{model.label} is started. Model session id: {lane.binding.session_id}\n"
                f"{shared}"
            )
        if lane.binding.pending_session_id:
            return (
                f"{model.label} is started. The model session id is created on the first send.\n"
                f"{shared}"
            )
        return f"{model.label} is started in this box.\n{shared}"

    def _apply_model_session_details(
        self,
        index: int,
        *,
        name: str,
        folder: str,
        model_key: str,
    ) -> None:
        """Save this box's model, and the shared wrapper name and folder."""
        lane = self.composer.lanes[index] if 0 <= index < len(self.composer.lanes) else None
        if lane is None:
            return
        if name:
            self._apply_wrapper_name(name)
        if folder and Path(folder).is_dir():
            self._remember_folder(folder)
            session = self.orchestrator.current()
            if session is not None:
                self.orchestrator.set_session_folder(folder)
        if model_key and model_key != lane.model_key():
            combo = lane.model
            found = combo.findData(model_key)
            if found >= 0:
                combo.setCurrentIndex(found)
        self._reload_details()
        self.status_label.setText(
            "Saved this model session. The name and folder are on the wrapper, "
            "so every box uses them."
        )

    def _same_model_session(self, binding: LaneBinding, model: RegisteredModel) -> bool:
        """True when this box is already sending to model.

        The plain Grok entry (``grok:``) is the same session after a refresh
        replaces it with a named Grok model. A different model is not.
        """
        if not binding.started or not binding.model_key:
            return False
        if binding.model_key == model.key:
            return True
        backend, _, name = binding.model_key.partition(":")
        if backend != model.backend:
            return False
        return name == "" or name == model.model

    def _ready_to_send(self, index: int, model: RegisteredModel) -> bool:
        """Point this box at model, then let Enter submit."""
        lane = self.composer.lanes[index]
        if self._same_model_session(lane.binding, model):
            if lane.binding.model_key != model.key:
                lane.binding.model_key = model.key
            return True
        return self._arm_lane(index, model)

    def _arm_lane(self, index: int, model: RegisteredModel) -> bool:
        """Start this box on model without closing the wrapper session."""
        missing = _missing_cli(model.backend)
        if missing:
            self.status_label.setText(missing)
            return False
        lane = self.composer.lanes[index]
        self._note_closed_model_session(index, lane.binding)
        if model.backend == "ollama":
            session = self.orchestrator.current()
            if session is not None and session.status == "open":
                self.orchestrator.set_ollama_model(model.model)
            lane.binding = LaneBinding(started=True, model_key=model.key)
        else:
            lane.binding = LaneBinding(
                started=True,
                pending_session_id=str(uuid.uuid4()),
                model_key=model.key,
            )
            if model.backend == "grok":
                self._save_grok_config(lane, model.model)
        self._sync_agent(index)
        self._reload_details()
        return True

    def _note_closed_model_session(self, index: int, binding: LaneBinding) -> None:
        session = self.orchestrator.current()
        if session is None or not binding.bound or not binding.session_id:
            return
        model = model_by_key(self._registry, binding.model_key) if binding.model_key else None
        if model is None:
            model = self.composer.model_at(index)
        if model is None:
            return
        label = "Grok Build" if model.backend == "grok" else model.label
        self.db.add_turn(
            session.id,
            actor="system",
            kind="message",
            content=f"{label} session: {binding.session_id}",
            visible_to_local=True,
        )
        self.orchestrator.transcript_changed.emit()

    def _end_lane(self, index: int, *, closing_box: bool = False) -> None:
        lane = self.composer.lanes[index]
        binding = lane.binding
        session = self.orchestrator.current()
        self._note_closed_model_session(index, binding)
        lane.binding = LaneBinding(handle=binding.handle)
        title = session.title if session else "the wrapper session"
        if closing_box:
            self._reload_details()
            return
        self.status_label.setText(
            f"Ended the model session in this box. {title} keeps the history."
        )
        self.composer.focus_lane(index)
        self._reload_details()

    def _show_session_details(self) -> None:
        self._reload_details()
        self.side_tabs.setCurrentWidget(self.session_details)

    def _change_wrapper_folder(self) -> None:
        session = self.orchestrator.current()
        if session is None:
            return
        start = session.cwd or self._default_local_folder()
        chosen = QFileDialog.getExistingDirectory(self, "Working folder", start)
        if not chosen:
            return
        path = str(Path(chosen).expanduser().resolve())
        if not Path(path).is_dir():
            return
        self._remember_folder(path)
        self.orchestrator.set_session_folder(path)
        self.status_label.setText(f"Working folder is {path}. Every model uses it.")

    def _reload_details(self) -> None:
        self.session_details.show_wrapper(self.orchestrator.current(), self._started_models())

    def _started_models(self) -> list[str]:
        lines: list[str] = []
        for lane in self.composer.lanes:
            model = self.composer.model_at(lane.index)
            if model is None or not lane.binding.started:
                continue
            parts = [f"Box {lane.index + 1}", model.label]
            if lane.binding.bound and lane.binding.session_id:
                parts.append(lane.binding.session_id)
            elif lane.binding.pending_session_id:
                parts.append("new session, not sent yet")
            lines.append(" · ".join(parts))
        return lines

    def _ensure_wrapper_open(self) -> bool:
        session = self.orchestrator.current()
        if session is not None and session.status == "open":
            return True
        dialog = self._ask_wrapper_session()
        if dialog is None:
            return False
        self._remember_folder(dialog.choice_folder)
        self.orchestrator.new_session(cwd=dialog.choice_folder, title=dialog.choice_name)
        return self.orchestrator.current() is not None

    def _ask_wrapper_session(self) -> WrapperSessionDialog | None:
        """Folder for a new wrapper session. The name field is the shared session name."""
        previous = self.composer.session_name()
        session = self.orchestrator.current()
        live = session is None or session.status != "open"
        dialog = WrapperSessionDialog(
            self._default_local_folder(),
            self,
            name=previous,
            on_name=self._apply_wrapper_name if live else None,
        )
        if not dialog.exec():
            if live:
                self._apply_wrapper_name(previous)
            return None
        return dialog

    def _apply_wrapper_name(self, name: str) -> None:
        """A name typed on any box is the wrapper session name, immediately."""
        self.composer.set_session_name(name)
        cleaned = " ".join(name.split())
        if len(cleaned) > 120:
            cleaned = cleaned[:117] + "..."
        session = self.orchestrator.current()
        if session is None:
            self._show_pending_wrapper_name(cleaned)
            return
        if cleaned and cleaned != session.title:
            self.orchestrator.rename_session(cleaned, announce=False)
        if cleaned:
            self.setWindowTitle(f"Monitor Maid — {cleaned}")
        self._reload_details()

    def _show_pending_wrapper_name(self, title: str) -> None:
        """Show a name in the session list before the wrapper session exists."""
        if self.orchestrator.session_id:
            return
        self.setWindowTitle(f"Monitor Maid — {title}" if title else "Monitor Maid")
        self.session_combo.blockSignals(True)
        pending = self.session_combo.findData("__pending__")
        if not title:
            if pending >= 0:
                self.session_combo.removeItem(pending)
            self.session_combo.blockSignals(False)
            return
        if pending < 0:
            self.session_combo.insertItem(0, title, "__pending__")
            pending = 0
        else:
            self.session_combo.setItemText(pending, title)
        self.session_combo.setCurrentIndex(pending)
        self.session_combo.blockSignals(False)

    def _grok_lane(self):
        for lane in self.composer.lanes:
            model = self.composer.model_at(lane.index)
            if model and model.backend == "grok" and lane.binding.started:
                return lane
        return None

    def _save_grok_config(self, lane, model_name: str) -> None:
        session = self.orchestrator.current()
        config = GrokBuildConfig(
            cwd=(session.cwd if session else "") or self.orchestrator.cwd,
            session_id=lane.binding.session_id,
            bound=lane.binding.bound,
            pending_session_id=lane.binding.pending_session_id,
            model=model_name,
            always_approve=lane.binding.always_approve,
            output_format="streaming-json",
        )
        save_config(config, self.orchestrator.grok_config_file())
        self._grok_connected = True

    def _offer_follow_up(self, session_id: str) -> None:
        """Return the cursor to the box that just finished, and resume that model session."""
        index = self._follow_lane
        if 0 <= index < len(self.composer.lanes) and session_id:
            lane = self.composer.lanes[index]
            lane.binding.started = True
            lane.binding.bound = True
            lane.binding.session_id = session_id
            lane.binding.pending_session_id = ""
            model = self.composer.model_at(index)
            if model and model.backend == "grok":
                self._save_grok_config(lane, model.model)
        self.composer.focus_lane(index)
        label = "the model"
        model = self.composer.model_at(index)
        if model is not None:
            label = model.label
        self.status_label.setText(f"Type a follow-up for {label}. Enter sends it.")

    def _announce_grok_session(self) -> None:
        config = load_config(self.orchestrator.grok_config_file())
        if not config.bound or not config.session_id:
            return
        self.status_label.setText(f"Grok Build session {config.session_id}")

    def _export_lane(self, index: int) -> None:
        model = self.composer.model_at(index)
        if model is None or model.backend not in SESSION_BACKENDS:
            return
        lane = self.composer.lanes[index]
        session = self.orchestrator.current()
        cwd = (session.cwd if session else "") or self.orchestrator.cwd
        session_id, accepted = QInputDialog.getText(
            self,
            f"Export {model.label}",
            "Session id",
            text=lane.binding.session_id,
        )
        if not accepted or not session_id.strip():
            return
        path, _selected = QFileDialog.getSaveFileName(
            self,
            f"Export {model.label}",
            f"{model.backend}-session.md",
            "Markdown (*.md)",
        )
        if not path:
            return
        if not path.endswith(".md"):
            path += ".md"
        target = Path(path)
        if target.exists():
            self.status_label.setText("That file already exists. Choose a new name.")
            return
        backend = model.backend
        gemini_home = self.orchestrator.gemini_home() if backend == "gemini" else None
        self.status_label.setText(f"Exporting the {model.label} session…")

        def work() -> None:
            try:
                if backend == "claude":
                    export_claude_session(session_id.strip(), target, cwd=cwd)
                elif backend == "gemini":
                    export_gemini_session(session_id.strip(), target, cwd=cwd, home=gemini_home)
                else:
                    export_session(session_id.strip(), target, cwd=cwd)
            except (GrokBuildError, ClaudeBuildError, GeminiBuildError) as exc:
                self._grok_job_done.emit(str(exc), False)
                return
            self._grok_job_done.emit(f"Exported {target}", True)

        threading.Thread(target=work, name="monitor-maid-export", daemon=True).start()

    def _delete_lane(self, index: int) -> None:
        model = self.composer.model_at(index)
        if model is None or model.backend not in SESSION_BACKENDS:
            return
        lane = self.composer.lanes[index]
        session = self.orchestrator.current()
        cwd = (session.cwd if session else "") or self.orchestrator.cwd
        session_id, accepted = QInputDialog.getText(
            self,
            f"Delete {model.label}",
            "Session id to delete",
            text=lane.binding.session_id,
        )
        if not accepted or not session_id.strip():
            return
        session_id = session_id.strip()
        confirm = QMessageBox.question(
            self,
            f"Delete {model.label}",
            f"Delete session {session_id}?\n\nThe wrapper history is kept. This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        backend = model.backend
        gemini_home = self.orchestrator.gemini_home() if backend == "gemini" else None
        self.status_label.setText(f"Deleting the {model.label} session…")

        def work() -> None:
            try:
                if backend == "claude":
                    delete_claude_session(session_id, cwd=cwd)
                elif backend == "gemini":
                    delete_gemini_session(session_id, cwd=cwd, home=gemini_home)
                else:
                    delete_session(session_id, cwd=cwd)
            except (GrokBuildError, ClaudeBuildError, GeminiBuildError) as exc:
                self._grok_job_done.emit(str(exc), False)
                return
            self._grok_job_done.emit(f"Deleted {backend} session {session_id}", True)

        self._forget_on_delete = session_id
        threading.Thread(target=work, name="monitor-maid-delete", daemon=True).start()

    def _on_grok_job(self, message: str, ok: bool) -> None:
        self.status_label.setText(message)
        forget = self._forget_on_delete
        self._forget_on_delete = ""
        if ok and forget and message.startswith("Deleted"):
            for lane in self.composer.lanes:
                if lane.binding.session_id == forget:
                    lane.binding = LaneBinding()
            config = load_config(self.orchestrator.grok_config_file())
            if config.session_id == forget:
                config.session_id = ""
                config.bound = False
                config.pending_session_id = ""
                save_config(config, self.orchestrator.grok_config_file())
                self._grok_connected = False
            return
        if not ok:
            self.orchestrator._notice(self.orchestrator.session_id, message)

    def _interact(self, index: int = 0) -> None:
        if self.orchestrator.current() is None:
            self.status_label.setText("Open a local session first.")
            return
        lane = self.composer.lanes[index] if 0 <= index < len(self.composer.lanes) else None
        model = self.composer.model_at(index) if lane is not None else None
        if (
            lane is None
            or model is None
            or model.backend not in SESSION_BACKENDS
            or not (lane.binding.bound or lane.binding.pending_session_id)
        ):
            self.status_label.setText("Start or resume Grok, Claude or Gemini in this box first.")
            return
        if model.backend == "grok":
            self._save_grok_config(lane, model.model)
        handle = self._sync_agent(index)
        self._follow_lane = index
        worker = "local"
        for agent in self.orchestrator.agents():
            if agent.stateless:
                worker = agent.handle
                break
        if handle is None or not self.orchestrator.delegate(handle, worker):
            if not self.status_label.text():
                self.status_label.setText("Could not start Delegate to local.")

    def _ask_local(self) -> None:
        items = self._selected()
        if not items:
            return
        dialog = AskDialog(
            "Send to the local model",
            f"{len(items)} selected item(s) will be sent as a user message.",
            "Using these items, continue.",
            self,
        )
        if dialog.exec():
            self.orchestrator.submit_selection_local(items, dialog.question())

    def _bundle(self):
        session = self.orchestrator.current()
        if session is None:
            return None
        return (
            session,
            self.db.list_turns(session.id),
            self.db.list_summaries(session.id),
            self.db.list_prompts(session.id),
            self.db.list_commands(session.id),
        )

    def _export(self) -> None:
        bundle = self._bundle()
        if bundle is None:
            return
        selected = self.history.selected_items()
        if selected:
            box = QMessageBox(self)
            box.setWindowTitle("Export")
            box.setText("Export the whole session, or only the checked history items?")
            whole = box.addButton("Whole session", QMessageBox.ButtonRole.AcceptRole)
            checked_only = box.addButton("Checked items", QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked is not whole and clicked is not checked_only:
                return
            if clicked is checked_only:
                path, _filter = QFileDialog.getSaveFileName(
                    self, "Export selection", "selection.md", "Markdown (*.md)"
                )
                if path:
                    _write(path, selection_to_markdown(selected))
                return
        path, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Export transcript",
            "transcript.md",
            "Markdown (*.md);;Plain text (*.txt)",
        )
        if not path:
            return
        session, turns, summaries, prompts, commands = bundle
        if path.endswith(".txt") or "Plain" in selected_filter:
            text = session_to_plaintext(session, turns, summaries, prompts, commands)
        else:
            text = session_to_markdown(session, turns, summaries, prompts, commands)
        _write(path, text)
        self.status_label.setText(f"Exported {path}")

    def _print(self) -> None:
        bundle = self._bundle()
        if bundle is None:
            return
        session, turns, summaries, prompts, commands = bundle
        document = QTextDocument()
        document.setHtml(session_to_html(session, turns, summaries, prompts, commands))
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        dialog = QPrintDialog(printer, self)
        if dialog.exec():
            document.print(printer)

    def _retry(self) -> None:
        if not self.orchestrator.retry_last():
            self.status_label.setText("Nothing to retry.")

    def _show_pending(self, lines: list) -> None:
        if not lines:
            self.pending_label.setText("")
            self.pending_label.hide()
            return
        preview = " · ".join(lines[:3])
        extra = f"  (+{len(lines) - 3})" if len(lines) > 3 else ""
        self.pending_label.setText(f"Queued: {preview}{extra}")
        self.pending_label.show()

    def _apply_grok_gate(self) -> None:
        ready = grok_available()
        missing = "The grok command is not on PATH."
        self._sync_prompt_grok_action()
        del ready, missing

    def _show_ollama(self, status: str) -> None:
        hints = {
            "offline": "Ollama is not running. Start it with `ollama serve`, then try again.",
            "timeout": "Ollama did not answer in time. Check that `ollama serve` is still running.",
        }
        if status == "online":
            was_down = self._ollama_down
            self._ollama_down = False
            self._ollama_watch.stop()
            self.ollama_label.setText("Ollama: online")
            self.ollama_hint.hide()
            self.ollama_hint.setText("")
            if was_down:
                self._refresh_model_list()
            return
        text = hints.get(status, f"Ollama: {status}")
        self._ollama_down = True
        self.ollama_label.setText(text)
        self.ollama_hint.setText(text)
        self.ollama_hint.show()
        if not self._quitting and not self._ollama_watch.isActive():
            self._ollama_watch.start()

    def _recheck_ollama(self) -> None:
        """Drop the serve warning once Ollama answers."""
        if self._quitting or not self.ollama_hint.isVisible():
            self._ollama_watch.stop()
            return
        self.orchestrator.check_ollama()

    def _show_busy(self, busy: bool) -> None:
        self._set_session_actions(not busy and self.orchestrator.accepting)

    def _apply_accepting(self, accepting: bool) -> None:
        session = self.orchestrator.current()
        open_session = session is not None and session.status == "open"
        self.composer.set_input_enabled(accepting and (open_session or session is None))
        self.act_end.setEnabled(accepting and open_session)
        self._set_session_actions(accepting and not self.orchestrator.busy)
        self._apply_grok_gate()

    def _set_session_actions(self, enabled: bool) -> None:
        self.session_combo.setEnabled(enabled)
        self.act_new.setEnabled(enabled)
        for lane in self.composer.lanes:
            lane.model.setEnabled(enabled)
            lane.name_edit.setEnabled(enabled)
            lane.session_button.setEnabled(enabled)
            lane.close_button.setEnabled(enabled)
        self.history.can_start = enabled
        self.act_create_summary.setEnabled(enabled)
        self.act_create_prompt.setEnabled(enabled)
        self.act_from_checked.setEnabled(enabled)
        self._sync_prompt_grok_action()

    def _sync_prompt_grok_action(self) -> None:
        ready = grok_available()
        session = self.orchestrator.current()
        open_session = session is not None and session.status == "open"
        self.act_create_prompt_grok.setEnabled(
            ready and open_session and self.orchestrator.accepting and not self.orchestrator.busy
        )
        self.act_create_prompt_grok.setToolTip(
            "" if ready else "The grok command is not on PATH."
        )

    def _show_shutdown(self, active: bool) -> None:
        self.progress.blockSignals(True)
        if active:
            self.progress.reset()
            self.progress.show()
        else:
            self.progress.hide()
        self.progress.blockSignals(False)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._quit_done:
            event.accept()
            return
        event.ignore()
        if self._quitting:
            return
        self._quitting = True
        self._ollama_watch.stop()
        self.orchestrator.request_end(self._finish_quit)

    def _finish_quit(self) -> None:
        self.progress.blockSignals(True)
        self.progress.hide()
        self.progress.blockSignals(False)
        self.orchestrator.mark_clean_exit()
        self._quit_done = True
        QTimer.singleShot(0, self.close)


def _missing_cli(backend: str) -> str:
    """Why a CLI backend cannot start, or an empty string when it can."""
    if backend == "grok" and not grok_available():
        return "grok was not found on PATH. Install Grok Build, then try again."
    if backend == "claude":
        from monitor_maid.claude_build import claude_available

        if not claude_available():
            return "claude was not found on PATH. Install Claude Code, then try again."
    if backend == "gemini" and not gemini_available():
        return (
            "gemini was not found on PATH. Install Gemini CLI "
            "(npm install -g @google/gemini-cli), then try again."
        )
    return ""


def _write(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
