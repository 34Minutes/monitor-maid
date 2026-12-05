"""Serial session controller.

Worker threads only perform network and process work. They never touch
SQLite or widgets. Results are applied on the GUI thread, one job at a time,
so a fast second message cannot land in the middle of an earlier reply.

Grok text is stored with visible_to_local=0. Command results that the local
model is allowed to see never include Grok's review.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from pathlib import Path
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from monitor_maid.config import Settings
from monitor_maid.context import (
    build_local_messages,
    build_review_input,
    compose_selection_prompt,
    fit_messages,
    grok_prompt_messages,
    normalise_prompt,
    normalise_summary,
    prompt_messages,
    seed_draft,
    shutdown_plan,
    summary_messages,
)
from monitor_maid.db import Database, utc_now
from monitor_maid.executor import ExecResult, execute
from monitor_maid.grok_build import (
    GrokBuildError,
    RunResult,
    RunSpec,
    config_path,
    load_config,
    messages_to_prompt,
    parse_extra_flags,
    run_prompt,
    save_config,
)
from monitor_maid.grok_build import grok_available
from monitor_maid.agents import BACKENDS, SESSION_BACKENDS, Agent, default_handle, valid_handle
from monitor_maid.claude_build import RunSpec as ClaudeSpec
from monitor_maid.claude_build import run_prompt as run_claude_prompt
from monitor_maid.gemini_build import RunSpec as GeminiSpec
from monitor_maid.gemini_build import ensure_home as ensure_gemini_home
from monitor_maid.gemini_build import home_dir as gemini_home_dir
from monitor_maid.gemini_build import run_prompt as run_gemini_prompt
from monitor_maid.instructions import (
    cut_after_requests,
    has_open_route,
    instruction_from_dict,
    parse_instructions,
    parse_prompts,
    parse_routes,
    strip_fences,
)
from monitor_maid.models import (
    SESSION_ACTORS,
    NO_SUBSTANTIAL,
    ApprovalRequest,
    ApprovalResult,
    CommandRecord,
    ForwardRequest,
    HistoryItem,
    Instruction,
    Job,
    LLMReply,
    Session,
    Step,
)
from monitor_maid.mcp_server import (
    SERVER_NAME,
    TOOL_NAMES,
    Caller,
    McpServer,
    ToolResult,
    write_grok_agent,
)
from monitor_maid.ollama_client import OllamaClient, OllamaError
from monitor_maid.prompts import (
    delegate_ask,
    results_prompt,
    return_prompt,
    route_task_prompt,
    routing_preamble,
)
from monitor_maid.policy import (
    apply_review_to_plan,
    assess_instruction,
    compile_denylist,
    escapes_cwd,
    parse_verdict,
    plan_approval,
    plan_route,
    route_final,
)

log = logging.getLogger("monitor_maid.orchestrator")

# How long a tool call may take, approvals included. Claude is told the same.
TOOL_WAIT_S = 30 * 60


class _ToolSlot:
    """Where the GUI thread leaves a tool result for the waiting HTTP thread."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result = ToolResult("No result.", True)

    def resolve(self, result: ToolResult) -> None:
        self.result = result
        self.done.set()


@dataclass
class _Nested:
    """A tool call running inside the current job, while its caller waits."""

    caller: Caller
    slot: _ToolSlot
    tool: str
    target: str
    outer_chain: list
    turns_before: frozenset
    commands_before: frozenset
    error: str = ""


@dataclass
class _Call:
    on_ok: Callable
    on_err: Callable
    nested: bool = False


class _Bridge(QObject):
    finished = pyqtSignal(int, object, object)
    health = pyqtSignal(object, object)
    # ticket, chat text so far. Emitted from the grok reader thread.
    grok_chunk = pyqtSignal(int, str)
    # caller, tool name, arguments, slot. Emitted from an MCP HTTP thread.
    tool_call = pyqtSignal(object, str, object, object)


class Orchestrator(QObject):
    transcript_changed = pyqtSignal()
    sessions_changed = pyqtSignal()
    session_changed = pyqtSignal()
    commands_changed = pyqtSignal()
    status_message = pyqtSignal(str)
    busy_changed = pyqtSignal(bool)
    queue_depth = pyqtSignal(int)
    pending_changed = pyqtSignal(list)
    ollama_status = pyqtSignal(str)
    shutdown_active = pyqtSignal(bool)
    shutdown_progress = pyqtSignal(str)
    accepting_changed = pyqtSignal(bool)
    grok_live = pyqtSignal(str)
    follow_up = pyqtSignal(str)
    agents_changed = pyqtSignal()
    # handle, CLI session id. Emitted when Grok or Claude reports its session.
    agent_bound = pyqtSignal(str, str)

    def __init__(self, db: Database, hooks, *, cwd: str, process_log_dir):
        super().__init__()
        self.db = db
        self.hooks = hooks
        self.launch_cwd = cwd
        self.cwd = cwd
        self.process_log_dir = process_log_dir
        self.session_id: str | None = None
        self.accepting = True
        self.queue: list[Job] = []
        self.busy = False
        self._job: Job | None = None
        self._bridge = _Bridge()
        self._bridge.finished.connect(self._on_worker)
        self._bridge.health.connect(self._on_health)
        self._bridge.grok_chunk.connect(self._on_grok_chunk)
        self._bridge.tool_call.connect(self._on_tool_call)
        self._stream_ticket = 0
        self._ticket = 0
        # Background calls by ticket. A tool call can run one while a Claude
        # run is still waiting for it.
        self._calls: dict[int, _Call] = {}
        self._health_live = False
        self._background = True
        self.mcp: McpServer | None = None
        self._mcp_failed = False
        self._nested: _Nested | None = None
        # Results of outer calls that came back while a tool call was running.
        self._deferred: list[Callable[[], None]] = []
        self._tool_queue: list[tuple[Caller, str, dict, _ToolSlot]] = []
        # (session, handle) of Claude runs that may call tools now.
        self._live_runs: set[tuple[str, str]] = set()
        self._failed: list[Step] = []
        self._retry_session: str | None = None
        self._chain: list[Step] = []
        self._instr_agent = "local"
        self._instrs: list[Instruction] = []
        self._instr_i = 0
        self._instr_session: str | None = None
        self._instr_turn_id: str | None = None
        self._after_instr: Callable[[], None] | None = None
        self._review_text: str | None = None

    def current(self) -> Session | None:
        if not self.session_id:
            return None
        return self.db.get_session(self.session_id)

    def new_session(
        self,
        ollama_model: str | None = None,
        cwd: str | None = None,
        title: str | None = None,
    ) -> Session:
        settings = Settings.load(self.db)
        model = (ollama_model or "").strip() or settings.ollama_model
        if (ollama_model or "").strip() and settings.ollama_model != model:
            settings.ollama_model = model
            settings.save(self.db)
        folder = (cwd or "").strip() or self.launch_cwd
        cleaned = " ".join((title or "").split()) or "New session"
        if len(cleaned) > 120:
            cleaned = cleaned[:117] + "..."
        session = self.db.create_session(
            title=cleaned,
            execution_mode=settings.default_execution_mode,
            auto_limit=settings.default_auto_limit,
            route_mode=settings.default_route_mode,
            route_limit=settings.default_route_limit,
            monitor_mode=settings.monitor_default,
            ollama_model=model,
            cwd=folder,
        )
        self.session_id = session.id
        self._apply_cwd(folder)
        self.db.set_last_session(session.id)
        self._emit_session()
        log.info("opened session %s", session.id)
        return session

    def select_session(self, session_id: str) -> None:
        if self.busy:
            self.status_message.emit("Wait for the current reply before switching sessions.")
            return
        self.session_id = session_id
        session = self.db.get_session(session_id)
        self._apply_cwd(session.cwd if session else "")
        self.db.set_last_session(session_id)
        self._failed = []
        self._emit_session()

    def clear_session(self) -> None:
        """Leave the window with no local session selected."""
        self.session_id = None
        self.cwd = self.launch_cwd
        self._failed = []
        self._emit_session()

    def set_session_folder(self, folder: str) -> None:
        """Use this directory for host commands in the open session."""
        session = self.current()
        cleaned = folder.strip()
        if session is None or not cleaned:
            return
        if session.cwd != cleaned:
            self.db.update_session(session.id, cwd=cleaned)
        self._apply_cwd(cleaned)
        self.session_changed.emit()

    def _apply_cwd(self, folder: str | None) -> None:
        cleaned = (folder or "").strip()
        self.cwd = cleaned or self.launch_cwd

    def reopen_current(self) -> None:
        session = self.current()
        if session is None or session.status == "open":
            return
        self.db.reopen_session(session.id)
        self._emit_session()

    def set_execution_mode(self, mode: str, limit: int | None = None) -> None:
        session = self.current()
        if session is None:
            return
        fields: dict = {"execution_mode": mode}
        if limit is not None:
            fields["auto_limit"] = max(0, int(limit))
        self.db.update_session(session.id, **fields)
        settings = Settings.load(self.db)
        settings.default_execution_mode = mode
        if limit is not None:
            settings.default_auto_limit = max(0, int(limit))
        settings.save(self.db)
        self.session_changed.emit()

    def set_relay_mode(self, mode: str, limit: int | None = None) -> None:
        self.set_route_mode(mode, limit)

    def set_route_mode(self, mode: str, limit: int | None = None) -> None:
        """How hand-offs between agents are approved, and N for one message."""
        session = self.current()
        if session is None:
            return
        fields: dict = {"route_mode": mode}
        if limit is not None:
            fields["route_limit"] = max(0, int(limit))
        self.db.update_session(session.id, **fields)
        settings = Settings.load(self.db)
        settings.default_route_mode = mode
        if limit is not None:
            settings.default_route_limit = max(0, int(limit))
        settings.save(self.db)
        self.session_changed.emit()

    def set_monitor_mode(self, enabled: bool) -> None:
        session = self.current()
        if session is None:
            return
        self.db.update_session(session.id, monitor_mode=bool(enabled))
        settings = Settings.load(self.db)
        settings.monitor_default = bool(enabled)
        settings.save(self.db)
        self.session_changed.emit()

    def set_ollama_model(self, model: str) -> None:
        """Use this model for the open session, and as the default after it."""
        session = self.current()
        cleaned = model.strip()
        if session is None or session.status != "open" or not cleaned:
            return
        changed = session.ollama_model != cleaned
        if changed:
            self.db.update_session(session.id, ollama_model=cleaned)
        local = self.db.get_agent(session.id, "local")
        if local is not None and local.backend == "ollama" and local.model != cleaned:
            local.model = cleaned
            self.db.save_agent(local)
            self.agents_changed.emit()
        settings = Settings.load(self.db)
        if settings.ollama_model != cleaned:
            settings.ollama_model = cleaned
            settings.save(self.db)
        if changed:
            self.session_changed.emit()

    # --- sending -----------------------------------------------------------

    def agents(self) -> list[Agent]:
        """Agents in the open session, oldest first."""
        session = self.current()
        if session is None:
            return []
        return self.db.list_agents(session.id)

    def agent(self, handle: str) -> Agent | None:
        session = self.current()
        if session is None:
            return None
        return self.db.get_agent(session.id, handle)

    def free_handle(self, backend: str, exclude: set[str] | None = None) -> str:
        """A handle for a new agent on backend that no box is using."""
        return default_handle(backend, set(exclude or set()))

    def ensure_agent(
        self,
        handle: str,
        backend: str,
        model: str = "",
        *,
        external_id: str | None = None,
        pending_id: str | None = None,
        always_approve: bool | None = None,
    ) -> Agent | None:
        """Create or update one agent in the open session.

        Leaving external_id or pending_id as None keeps what is stored, so
        a box that re-sends does not forget the CLI session it is resuming.
        """
        session = self.current()
        if session is None or not valid_handle(handle) or backend not in BACKENDS:
            return None
        existing = self.db.get_agent(session.id, handle)
        if existing is not None and existing.backend != backend:
            existing = None
        agent = Agent(
            session_id=session.id,
            handle=handle,
            backend=backend,
            model=model if model or existing is None else existing.model,
            external_id=(
                external_id
                if external_id is not None
                else (existing.external_id if existing else "")
            ),
            pending_id=(
                pending_id
                if pending_id is not None
                else (existing.pending_id if existing else "")
            ),
            always_approve=(
                always_approve
                if always_approve is not None
                else (existing.always_approve if existing else False)
            ),
        )
        saved = self.db.save_agent(agent)
        if handle == "local" and backend == "ollama" and model and session.ollama_model != model:
            self.db.update_session(session.id, ollama_model=model)
        self.agents_changed.emit()
        return saved

    def send(self, handle: str, text: str) -> bool:
        """Send the person's message to one agent."""
        return self.send_many([(handle, text)])

    def send_many(self, items: list[tuple[str, str]]) -> bool:
        """Send several messages in order. Each agent finishes before the next starts."""
        steps = [
            Step(handle=handle, text=text.strip(), kind="message")
            for handle, text in items
            if text and text.strip()
        ]
        if not steps or not self._can_submit():
            return False
        session = self.current()
        assert session is not None
        for step in steps:
            if self.db.get_agent(session.id, step.handle) is None:
                self.status_message.emit(f"There is no @{step.handle} in this session.")
                return False
        self._enqueue(Job(kind="send", steps=steps, label=steps[0].text or ""))
        return True

    def delegate(self, handle: str, worker: str = "local") -> bool:
        """Ask a Grok or Claude agent for one task @worker can do."""
        session = self.current()
        if session is None:
            self.status_message.emit("Open a local session first.")
            return False
        agent = self.db.get_agent(session.id, handle)
        if agent is None or agent.stateless:
            self.status_message.emit("Start Grok, Claude or Gemini in a box first.")
            return False
        if agent.backend == "grok" and not grok_available():
            self.status_message.emit(
                "grok was not found on PATH. Install Grok Build, then try again."
            )
            return False
        if self.db.get_agent(session.id, worker) is None:
            self.status_message.emit(f"There is no @{worker} in this session.")
            return False
        if session.route_limit <= 0 and session.route_mode != "manual":
            self.status_message.emit(
                "Hop limit is 0. Raise the hop limit N to allow a hand-off."
            )
            return False
        if not self._can_submit():
            return False
        self._enqueue(
            Job(
                kind="send",
                steps=[Step(handle=handle, text=delegate_ask(worker), kind="delegate")],
                label=f"Delegate to @{worker}",
            )
        )
        return True

    # Older entry points. They address the default agents by handle.

    def submit_local(self, text: str) -> bool:
        return self.send("local", text)

    def submit_grok(self, text: str) -> bool:
        handle = self._first_handle("grok")
        if handle is None:
            handle = "grok"
            self.ensure_agent(handle, "grok")
        return self.send(handle, text)

    def submit_agent(
        self,
        text: str,
        *,
        backend: str,
        model: str,
        resume_id: str | None,
        new_session_id: str | None,
        always_approve: bool,
        cwd: str = "",
        lane: int = -1,
        handle: str | None = None,
    ) -> bool:
        """Send one box to Grok or Claude. The wrapper session stores the turn."""
        if backend not in SESSION_BACKENDS or not text.strip() or not self._can_submit():
            return False
        name = handle or self._first_handle(backend) or backend
        self.ensure_agent(
            name,
            backend,
            model,
            external_id=resume_id or "",
            pending_id="" if resume_id else (new_session_id or ""),
            always_approve=always_approve,
        )
        return self.send(name, text)

    def submit_both(self, local_text: str, grok_text: str) -> bool:
        items: list[tuple[str, str]] = []
        if local_text.strip():
            items.append(("local", local_text))
        if grok_text.strip():
            handle = self._first_handle("grok")
            if handle is None:
                handle = "grok"
                self.ensure_agent(handle, "grok")
            items.append((handle, grok_text))
        return self.send_many(items)

    def submit_selection_local(self, items: list[HistoryItem], question: str) -> bool:
        if not items:
            return False
        return self.send("local", compose_selection_prompt(items, question, for_local=True))

    def submit_selection_grok(self, items: list[HistoryItem], question: str) -> bool:
        if not items:
            return False
        handle = self._first_handle("grok")
        if handle is None:
            handle = "grok"
            self.ensure_agent(handle, "grok")
        return self.send(handle, compose_selection_prompt(items, question))

    def submit_interact(self, handle: str | None = None) -> bool:
        """Delegate to Local from the first Grok agent, or the one named."""
        if self.current() is None:
            self.status_message.emit("Open a local session first.")
            return False
        name = (
            handle
            or self._first_handle("grok")
            or self._first_handle("claude")
            or self._first_handle("gemini")
        )
        if name is None:
            if not grok_available():
                self.status_message.emit(
                    "grok was not found on PATH. Install Grok Build, then try again."
                )
                return False
            name = "grok"
            self.ensure_agent(name, "grok")
        return self.delegate(name, "local")

    def _first_handle(self, backend: str) -> str | None:
        for agent in self.agents():
            if agent.backend == backend:
                return agent.handle
        return None

    def retry_last(self) -> bool:
        if not self._failed or not self._can_submit():
            return False
        if self._retry_session != self.session_id:
            return False
        steps = [replace(step, stored=True) for step in self._failed]
        self._failed = []
        self._enqueue(Job(kind="send", steps=steps, session_id=self._retry_session, label="Retry"))
        return True

    def request_summary(self) -> bool:
        """Ask the local model for a summary and store it. The session stays open."""
        return self._request_note("summary")

    def request_prompt(self, author: str = "local_llm") -> bool:
        """Ask the local model or Grok for a prompt. Store one only if the reply marks it."""
        if author == "grok":
            return self._request_note("prompt_grok")
        return self._request_note("prompt")

    def selection_draft(self, items: list[HistoryItem]) -> str:
        """Reload the chosen rows and return the text for the input box.

        Nothing is written to the session. The user edits this text and sends
        it when they are ready.
        """
        return seed_draft(self._reload_items(items))

    def rename_session(self, title: str, *, announce: bool = True) -> bool:
        """Keep a name the user chose. Later messages do not replace it.

        Live edits from an input box pass announce=False so the toolbar updates
        without a status line on every keystroke.
        """
        session = self.current()
        if session is None:
            if announce:
                self.status_message.emit("Open a session first.")
            return False
        cleaned = " ".join(title.split())
        if not cleaned:
            if announce:
                self.status_message.emit("Type a name for the session.")
            return False
        if len(cleaned) > 120:
            cleaned = cleaned[:117] + "..."
        if cleaned != session.title:
            self.db.update_session(session.id, title=cleaned)
            if announce:
                self._emit_session()
            else:
                self.sessions_changed.emit()
        if announce:
            self.status_message.emit("Session renamed.")
        return True

    def request_end(
        self,
        on_done: Callable[[], None],
        session_id: str | None = None,
        *,
        store_notes: bool = True,
    ) -> None:
        self.accepting = False
        self.accepting_changed.emit(False)
        sid = session_id or self.session_id
        if sid is None:
            QTimer.singleShot(0, on_done)
            return
        if store_notes:
            self.status_message.emit("Ending the session after queued messages finish.")
        else:
            self.status_message.emit("Closing the session without a summary.")
        self._enqueue(
            Job(kind="end", session_id=sid, on_done=on_done, store_notes=store_notes)
        )

    def cancel_shutdown(self) -> None:
        job = self._job
        if job is None or job.kind != "end":
            return
        self._invalidate_worker()
        if job.session_id:
            self._store_shutdown(job.session_id, "Summary skipped.")
        self._finish_job()

    def abandon(self, session_id: str) -> None:
        note = "Session was interrupted and closed without a summary."
        self.db.add_summary(session_id, note)
        self.db.add_turn(
            session_id,
            actor="system",
            kind="summary",
            content=note,
            visible_to_local=False,
        )
        self.db.mark_closed(session_id)
        self._emit_session()

    def mark_clean_exit(self) -> None:
        self.stop_mcp()
        self._background = False
        self.db.set_running(False, self.session_id)

    def check_ollama(self) -> None:
        if self._health_live:
            return
        self._health_live = True
        settings = Settings.load(self.db)
        client = OllamaClient(settings.ollama_url, settings.ollama_num_ctx)

        def work() -> None:
            try:
                models = client.list_models()
                error = None
            except Exception as exc:  # noqa: BLE001 — surface any probe failure in the status bar
                models = None
                error = exc
            _emit_bridge(self, "health", models, error)

        threading.Thread(target=work, name="monitor-maid-health", daemon=True).start()

    # --- queue -------------------------------------------------------------

    def _can_submit(self) -> bool:
        if not self.accepting:
            self.status_message.emit("The session is ending. This message was not queued.")
            return False
        session = self.current()
        if session is None:
            return False
        if session.status != "open":
            self.status_message.emit("This session is closed. Reopen it to continue.")
            return False
        return True

    def _enqueue(self, job: Job) -> None:
        if job.session_id is None:
            job.session_id = self.session_id
        self.queue.append(job)
        self._emit_queue()
        self._pump()

    def _emit_queue(self) -> None:
        pending = []
        for job in self.queue:
            text = job.label or job.kind
            pending.append(" ".join(str(text).split())[:80])
        self.queue_depth.emit(len(self.queue) + (1 if self.busy else 0))
        self.pending_changed.emit(pending)

    def _emit_session(self) -> None:
        self.sessions_changed.emit()
        self.session_changed.emit()
        self.transcript_changed.emit()
        self.commands_changed.emit()

    def _pump(self) -> None:
        if self.busy or not self.queue:
            return
        self.busy = True
        self.busy_changed.emit(True)
        self._job = self.queue.pop(0)
        self._emit_queue()
        job = self._job
        try:
            if job.kind == "end":
                self._start_end()
            elif job.kind == "send":
                self._start_steps(job)
            elif job.kind == "make_summary":
                self._start_manual_summary(job.session_id or "")
            elif job.kind == "make_prompt":
                self._start_manual_prompt(job.session_id or "")
            elif job.kind == "make_prompt_grok":
                self._start_grok_prompt(job.session_id or "")
            else:
                log.error("unknown job kind %s", job.kind)
                self._finish_job()
        except Exception:
            log.exception("failed to start job %s", job.kind)
            self._notice(job.session_id, "The app failed while starting that message.")
            self._finish_job()

    def _finish_job(self) -> None:
        if self._nested is not None:
            # Never leave a caller waiting on a job that is gone.
            self._nested.slot.resolve(ToolResult("The Monitor Maid job ended.", True))
            self._nested = None
        job = self._job
        self._job = None
        self._instrs = []
        self._after_instr = None
        self._chain = []
        self.busy = False
        self.busy_changed.emit(False)
        self.shutdown_active.emit(False)
        self._emit_queue()
        callback = job.on_done if job else None
        if self.queue:
            self._pump()
        if callback:
            callback()

    # --- steps -------------------------------------------------------------

    def _start_steps(self, job: Job) -> None:
        sid = job.session_id or ""
        if self.db.get_session(sid) is None:
            self._finish_job()
            return
        # The hop budget belongs to one message from the person.
        self.db.update_session(sid, route_used=0)
        self.session_changed.emit()
        self._chain = list(job.steps)
        self._next_step()

    def _next_step(self) -> None:
        if not self._chain:
            self._end_chain()
            return
        step = self._chain.pop(0)
        if step.kind in {"route", "return", "results"}:
            self._gate(step)
            return
        self._run_step(step)

    def _stop_chain(self, sid: str, text: str) -> None:
        self._chain = []
        self._notice(sid, text)
        if self._nested is not None:
            self._nested.error = text
        self._end_chain()

    def _end_chain(self) -> None:
        """The chain is empty: end the tool call it belongs to, or the job."""
        if self._nested is not None:
            self._end_nested()
        else:
            self._finish_job()

    def _gate(self, step: Step, run: Callable[[Step], None] | None = None) -> None:
        """Every model-to-model delivery is a hop. Ask, run, or stop by the route mode."""
        sid = self._job.session_id if self._job else ""
        session = self.db.get_session(sid or "")
        if session is None:
            self._finish_job()
            return
        plan = plan_route(session.route_mode, session.route_used, session.route_limit)
        if plan == "stop":
            self._stop_chain(
                sid,
                f"Stopped after {session.route_used} hand-offs. "
                f"@{step.source or 'host'} → @{step.handle} was not sent.",
            )
            return
        if plan == "auto":
            self._take_hop(sid, step, run)
            return
        warnings = []
        if session.route_mode == "auto_n":
            warnings.append(
                f"{session.route_used} of {session.route_limit} automatic hand-offs are used."
            )
        preview = step.text if step.text else step.report
        self.hooks.open_forward(
            ForwardRequest(
                text=preview or "",
                partial=False,
                warnings=warnings,
                source=step.source,
                target=step.handle,
                kind=step.kind,
            ),
            lambda accepted, sid=sid, step=step: (
                self._take_hop(sid, step, run)
                if accepted
                else self._stop_chain(
                    sid,
                    f"@{step.source or 'host'} → @{step.handle} was not sent. "
                    "The rest of this hand-off chain was stopped.",
                )
            ),
        )

    def _take_hop(self, sid: str, step: Step, run: Callable[[Step], None] | None = None) -> None:
        session = self.db.get_session(sid)
        if session is None:
            self._finish_job()
            return
        used = session.route_used + 1
        self.db.update_session(sid, route_used=used)
        self.session_changed.emit()
        step.final = route_final(session.route_mode, used, session.route_limit)
        (run or self._run_step)(step)

    def _run_step(self, step: Step) -> None:
        sid = self._job.session_id if self._job else ""
        agent = self.db.get_agent(sid or "", step.handle)
        if not sid or agent is None:
            self._notice(sid, f"There is no @{step.handle} in this session.")
            self._next_step()
            return
        if agent.backend == "grok" and not grok_available():
            self._notice(sid, "grok was not found on PATH. Install Grok Build, then try again.")
            self._next_step()
            return
        if step.commands_before is None:
            step.commands_before = frozenset(r.id for r in self.db.list_commands(sid))
        prompt = self._delivery_text(sid, agent, step)
        if not step.stored:
            self._store_delivery(sid, agent, step, prompt)
            step.stored = True
        if agent.stateless:
            self._call_stateless(sid, agent, step)
        else:
            self._call_session_agent(sid, agent, step, prompt or "")

    def _delivery_text(self, sid: str, agent: Agent, step: Step) -> str | None:
        """What this agent is sent. A stateless agent reads results from its own turns."""
        if step.kind == "results":
            if agent.stateless:
                return None
            return results_prompt(step.report, final=step.final)
        if step.kind == "return":
            return return_prompt(step.source, step.text or "", step.report, final=step.final)
        if step.kind == "route":
            return route_task_prompt(
                step.source, step.text or "", receiver_knows=not agent.stateless
            )
        return step.text

    def _store_delivery(self, sid: str, agent: Agent, step: Step, prompt: str | None) -> None:
        if prompt is None:
            return
        if step.kind == "message":
            metadata: dict = {"channel": agent.handle}
            if agent.model:
                metadata["model"] = agent.model
            self.db.add_turn(sid, actor="user", kind="message", content=prompt,
                             metadata=metadata, agent=agent.handle)
        elif step.kind == "delegate":
            self.db.add_turn(sid, actor="user", kind="message", content=prompt,
                             metadata={"channel": agent.handle, "delegate": True},
                             agent=agent.handle)
        elif step.kind == "results":
            self.db.add_turn(sid, actor="system", kind="host_report", content=prompt,
                             agent=agent.handle)
        else:
            self.db.add_turn(
                sid,
                actor="user",
                kind="relay",
                content=prompt,
                metadata={
                    "from": step.source,
                    "to": agent.handle,
                    "relay": True,
                    "return": step.kind == "return",
                },
                agent=agent.handle,
            )
        self.transcript_changed.emit()
        self.sessions_changed.emit()

    def _call_stateless(self, sid: str, agent: Agent, step: Step) -> None:
        settings = Settings.load(self.db)
        session = self.db.get_session(sid)
        model = agent.model or (session.ollama_model if session else "") or settings.ollama_model
        messages = build_local_messages(self.db.list_turns(sid), cwd=self.cwd, agent=agent.handle)
        client = OllamaClient(settings.ollama_url, settings.ollama_num_ctx)
        timeout = settings.ollama_timeout
        who = "the local model" if agent.handle == "local" else f"@{agent.handle}"
        self.status_message.emit(f"Waiting for {who} ({model})…")

        def work() -> LLMReply:
            return _local_chat(client, model, messages, timeout)

        def ok(reply: LLMReply) -> None:
            self._report_trim(reply, model)
            self._on_reply(sid, agent, step, reply.text, reply.text)

        def err(exc: Exception) -> None:
            self._step_failed(sid, step, _ollama_message(exc, settings.ollama_url, model))

        self._run(work, ok, err)

    def _call_session_agent(self, sid: str, agent: Agent, step: Step, text: str) -> None:
        prompt = self._session_prompt(sid, agent, step, text)
        session = self.db.get_session(sid)
        cwd = ((session.cwd if session else "") or self.cwd).strip()
        resume = agent.external_id or None
        new_id = None if resume else (agent.pending_id or None)
        model = agent.model.strip() or None
        token = None
        agent_file = None
        if agent.backend == "claude":
            spec = ClaudeSpec(
                cwd=cwd,
                prompt=prompt,
                resume_id=resume,
                new_session_id=new_id,
                model=model,
                always_approve=agent.always_approve,
            )
            server = self._ensure_mcp()
            if server is not None:
                token = server.issue(Caller(sid, agent.handle))
                spec.extra_args = [
                    "--mcp-config",
                    server.client_config(token),
                    "--allowedTools",
                    ",".join(f"mcp__{SERVER_NAME}__{name}" for name in TOOL_NAMES),
                ]
                spec.env = {"MCP_TOOL_TIMEOUT": str(TOOL_WAIT_S * 1000)}
                self._live_runs.add((sid, agent.handle))
            runner = run_claude_prompt
        elif agent.backend == "gemini":
            spec = GeminiSpec(
                cwd=cwd,
                prompt=prompt,
                resume_id=resume,
                new_session_id=new_id,
                model=model,
                always_approve=agent.always_approve,
                home=str(self.gemini_home()),
            )
            server = self._ensure_mcp()
            if server is not None:
                token = server.issue(Caller(sid, agent.handle))
                # The home's settings name the server by these variables.
                spec.mcp = True
                spec.env = {"MAID_MCP_URL": server.url, "MAID_MCP_TOKEN": token}
                self._live_runs.add((sid, agent.handle))
            runner = run_gemini_prompt
        else:
            spec = RunSpec(
                cwd=cwd,
                prompt=prompt,
                resume_id=resume,
                new_session_id=new_id,
                model=model,
                always_approve=agent.always_approve,
                output_format="streaming-json",
            )
            server = self._ensure_mcp()
            if server is not None:
                token = server.issue(Caller(sid, agent.handle))
                try:
                    agent_file = write_grok_agent(server, token)
                except OSError as exc:
                    log.warning("Grok runs without the maid tools: %s", exc)
                    server.revoke(token)
                    token = None
                else:
                    spec.extra_args = ["--agent", str(agent_file)]
                    self._live_runs.add((sid, agent.handle))
            runner = run_prompt
        label = BACKENDS[agent.backend].label
        self.status_message.emit(f"{label} (@{agent.handle}) is running…")
        self._stream_ticket += 1
        ticket = self._stream_ticket

        def on_update(snapshot: str) -> None:
            self._bridge.grok_chunk.emit(ticket, snapshot)

        def work():
            return runner(spec, on_update)

        def run_over() -> None:
            if token is not None and self.mcp is not None:
                self.mcp.revoke(token)
            if agent_file is not None:
                agent_file.unlink(missing_ok=True)
            self._live_runs.discard((sid, agent.handle))

        def ok(result) -> None:
            run_over()
            if result.session_id:
                self._bind_agent(sid, agent, result.session_id)
            shown = result.display or result.text
            if result.refused:
                self.db.add_turn(
                    sid,
                    actor=agent.actor,
                    kind="refusal",
                    content=shown or f"{label} refused the request.",
                    agent=agent.handle,
                )
                self.transcript_changed.emit()
                self._stop_chain(sid, f"@{agent.handle} refused the request. Nothing was forwarded.")
                return
            if step.kind in {"message", "delegate"} and result.session_id:
                self.follow_up.emit(result.session_id)
            self._on_reply(sid, agent, step, result.text or shown, shown)

        def err(exc: Exception) -> None:
            run_over()
            session_id = getattr(exc, "session_id", None)
            if session_id:
                self._bind_agent(sid, agent, str(session_id))
            partial = getattr(exc, "text", "") or ""
            if partial.strip():
                self.db.add_turn(sid, actor=agent.actor, kind="message",
                                 content=partial, agent=agent.handle)
            self._step_failed(sid, step, f"{label} (@{agent.handle}) request failed: {exc}")

        self._run(work, ok, err)

    def _session_prompt(self, sid: str, agent: Agent, step: Step, text: str) -> str:
        """Add the routing note on a new CLI session, and host results it has not seen."""
        parts: list[str] = []
        if not agent.external_id:
            others = [
                other.label()
                for other in self.db.list_agents(sid)
                if other.handle != agent.handle
            ]
            tools = self._ensure_mcp() is not None
            parts.append(routing_preamble(agent.handle, others, tools=tools))
        if step.kind == "message":
            unseen = self._unseen_results(sid, agent.handle)
            if unseen:
                parts.append(
                    "Host results from your earlier commands:\n\n" + unseen + "\n\n---\n\n"
                )
        parts.append(text)
        return "".join(parts)

    def _unseen_results(self, sid: str, handle: str) -> str:
        """Command results stored for handle since the last thing it was sent."""
        pending: list[str] = []
        turns = self.db.list_turns(sid)
        # The newest turn is the delivery just stored, so skip it.
        for turn in reversed(turns[:-1]):
            if turn.agent != handle:
                continue
            if turn.actor == "user" or turn.kind == "host_report":
                break
            if turn.kind == "command_result":
                pending.append(turn.content)
        pending.reverse()
        return _clip_report("\n\n".join(pending)) if pending else ""

    def _bind_agent(self, sid: str, agent: Agent, session_id: str) -> None:
        current = self.db.get_agent(sid, agent.handle) or agent
        if current.external_id != session_id or current.pending_id:
            current.external_id = session_id
            current.pending_id = ""
            self.db.save_agent(current)
        agent.external_id = session_id
        agent.pending_id = ""
        if agent.backend == "grok":
            self._remember_grok(session_id, agent)
        self.agent_bound.emit(agent.handle, session_id)
        self.status_message.emit(f"{BACKENDS[agent.backend].label} session {session_id}")

    def _step_failed(self, sid: str, step: Step, message: str) -> None:
        """Keep the failed delivery for Retry, then carry on with other steps."""
        self._failed.append(step)
        self._retry_session = sid
        self._notice(sid, message)
        if self._nested is not None:
            self._nested.error = message
        # Work that depended on this agent's outcome cannot continue.
        self._chain = [s for s in self._chain if s.kind == "message"]
        self._next_step()

    def _on_reply(self, sid: str, agent: Agent, step: Step, text: str, shown: str) -> None:
        self._failed = [s for s in self._failed if s.handle != agent.handle]
        if agent.stateless:
            text = shown = cut_after_requests(text)
        turn = self._add_model_reply(sid, shown, agent)
        before = {r.id for r in self.db.list_commands(sid)}
        found = parse_instructions(text, explicit_only=not agent.stateless)
        self._begin_instructions(
            sid,
            turn.id,
            found,
            lambda: self._after_reply(sid, agent, step, text, before),
            agent=agent.handle,
        )

    def _after_reply(
        self,
        sid: str,
        agent: Agent,
        step: Step,
        text: str,
        before: set[str],
    ) -> None:
        """Decide what follows one reply: host results, routes, or the outcome to the sender."""
        if self.db.get_session(sid) is None:
            self._finish_job()
            return
        records = [r for r in self.db.list_commands(sid) if r.id not in before]
        # Rejected and blocked requests go back too, so the agent knows they did
        # not run instead of waiting on (or guessing) their output.
        if records and not step.final:
            self._chain.insert(
                0,
                Step(
                    handle=agent.handle,
                    text=None,
                    kind="results",
                    source="host",
                    report=_command_report(records),
                    reply_chain=step.reply_chain,
                    commands_before=step.commands_before,
                ),
            )
            self._next_step()
            return
        follow: list[Step] = []
        returns_here = False
        if not step.final:
            known = {a.handle for a in self.db.list_agents(sid)}
            for route in parse_routes(text):
                if route.target == agent.handle:
                    continue
                if route.target not in known:
                    self._notice(sid, f"@{agent.handle} addressed @{route.target}, which is not in this session.")
                    continue
                if self._nested is not None and not self._is_stateless(sid, route.target):
                    # Grok and Claude may be mid-run, waiting on this very call.
                    self._notice(
                        sid,
                        f"@{agent.handle} addressed @{route.target} during a tool call. "
                        "Only local models can take work then. It was not sent.",
                    )
                    continue
                follow.append(
                    Step(
                        handle=route.target,
                        text=route.text,
                        kind="route",
                        source=agent.handle,
                        reply_chain=((agent.handle,) + step.reply_chain) if route.reply else (),
                    )
                )
                returns_here = returns_here or route.reply
            if has_open_route(text):
                self._notice(sid, f"@{agent.handle} opened a maid-to fence and did not close it. It was not sent.")
        if not returns_here and step.reply_chain:
            done = [
                r for r in self.db.list_commands(sid)
                if r.id not in (step.commands_before or frozenset())
            ]
            follow.append(
                Step(
                    handle=step.reply_chain[0],
                    text=_clip_report(strip_fences(text)),
                    kind="return",
                    source=agent.handle,
                    # The sender delegated so it would not have to read this output.
                    report=_command_report(done, brief=True),
                    reply_chain=step.reply_chain[1:],
                )
            )
        self._chain[0:0] = follow
        self._next_step()

    def _begin_instructions(
        self,
        sid: str,
        turn_id: str,
        found: list[Instruction],
        on_complete: Callable[[], None],
        *,
        agent: str = "local",
    ) -> None:
        self._instr_agent = agent
        self._instrs = found
        self._instr_i = 0
        self._instr_session = sid
        self._instr_turn_id = turn_id
        self._after_instr = on_complete
        if not found:
            on_complete()
            return
        self._next_instruction()

    def _next_instruction(self) -> None:
        if self._instr_i >= len(self._instrs):
            callback = self._after_instr or self._finish_job
            self._after_instr = None
            callback()
            return
        instruction = self._instrs[self._instr_i]
        self._instr_i += 1
        self._consider(instruction)

    def _consider(self, instruction: Instruction) -> None:
        sid = self._instr_session or ""
        session = self.db.get_session(sid)
        settings = Settings.load(self.db)
        patterns, errors = compile_denylist(settings.denylist)
        for error in errors:
            log.warning("skipping denylist entry: %s", error)
        outside = escapes_cwd(instruction.path, self.cwd) if instruction.path else False
        safety = assess_instruction(instruction, patterns, outside_cwd=outside)
        mode = session.execution_mode if session else "manual"
        used = session.auto_used if session else 0
        limit = session.auto_limit if session else 0
        plan = plan_approval(mode, used, limit, safety)
        self._review_text = None
        if plan == "block":
            self._finish_decision(instruction, "blocked", "blocked", " ".join(safety.reasons), None)
            request = self._approval_request(
                instruction, safety.reasons, blocked=True, review=None, review_error=None, reason="Blocked"
            )
            self.hooks.show_blocked(request, self._next_instruction)
            return
        wants_review = settings.grok_review_before_exec
        if wants_review and grok_available():
            self._review_command(
                instruction,
                lambda text, error: self._after_prefetch(plan, instruction, text, error),
            )
            return
        if wants_review and plan == "auto":
            plan = "manual"
            safety.reasons = list(safety.reasons) + [
                "Grok review is required before automatic execution, and grok is not on PATH."
            ]
        self._dispatch(plan, instruction, None, None, safety.reasons)

    def _after_prefetch(self, plan: str, instruction: Instruction, text: str | None, error: Exception | None) -> None:
        verdict = parse_verdict(text)
        failed = error is not None
        plan = apply_review_to_plan(plan, verdict, review_required=True, review_failed=failed)
        warnings = []
        if failed:
            warnings.append(f"Grok review failed: {error}")
        elif text:
            warnings.append(f"Grok review ({verdict}).")
        self._dispatch(plan, instruction, text, str(error) if error else None, warnings)

    def _dispatch(
        self,
        plan: str,
        instruction: Instruction,
        review_text: str | None,
        review_error: str | None,
        warnings: list[str],
    ) -> None:
        self._review_text = review_text
        if plan == "auto":
            self._execute(instruction, "auto", review_text)
            return
        reason = "Needs approval."
        if plan == "manual" and warnings:
            reason = warnings[0]
        request = self._approval_request(
            instruction,
            warnings,
            blocked=False,
            review=review_text,
            review_error=review_error,
            reason=reason,
        )
        self.hooks.open_approval(
            request,
            lambda result: self._on_approval(instruction, result, review_text),
        )

    def _on_approval(
        self,
        instruction: Instruction,
        result: ApprovalResult,
        review_text: str | None,
    ) -> None:
        if result.decision == "review":
            edited = self._edited(instruction, result)
            self._review_command(
                edited,
                lambda text, error: self._dispatch(
                    "manual",
                    edited,
                    text,
                    str(error) if error else None,
                    [f"Grok review failed: {error}"] if error else ["Review attached."],
                ),
            )
            return
        if result.decision != "approve":
            self._finish_decision(instruction, "rejected", "rejected", "Rejected by the user.", review_text)
            self._next_instruction()
            return
        edited = self._edited(instruction, result)
        settings = Settings.load(self.db)
        patterns, _errors = compile_denylist(settings.denylist)
        outside = escapes_cwd(edited.path, self.cwd) if edited.path else False
        safety = assess_instruction(edited, patterns, outside_cwd=outside)
        if safety.level == "block":
            self._finish_decision(edited, "blocked", "blocked", " ".join(safety.reasons), review_text)
            self._next_instruction()
            return
        self._execute(edited, "approved", review_text)

    def _execute(self, instruction: Instruction, decision: str, review_text: str | None) -> None:
        sid = self._instr_session or ""
        settings = Settings.load(self.db)
        patterns, _errors = compile_denylist(settings.denylist)
        if decision == "auto":
            session = self.db.get_session(sid)
            if session is not None:
                self.db.update_session(sid, auto_used=session.auto_used + 1)
                self.session_changed.emit()
        allowed = self.db.allowed_pids()
        timeout = settings.command_timeout
        log_dir = self.process_log_dir
        cwd = self.cwd
        mode = "auto" if decision == "auto" else "approved"
        self.status_message.emit(f"Running {instruction.op} ({decision})…")

        def work() -> ExecResult:
            return execute(
                instruction,
                decision=mode,
                timeout=timeout,
                cwd_default=cwd,
                denylist=patterns,
                allowed_pids=allowed,
                log_dir=log_dir,
            )

        def ok(result: ExecResult) -> None:
            if result.refused:
                self._finish_decision(
                    instruction,
                    "blocked",
                    "blocked",
                    result.error or "Refused.",
                    review_text,
                    result,
                )
            else:
                status = "timeout" if result.timed_out else ("done" if result.ok else "failed")
                self._finish_decision(instruction, status, decision, result.error or "", review_text, result)
                if instruction.op == "start_process" and result.pid:
                    self.db.add_process(result.pid, sid, instruction.command or "", result.log_path or "")
                if instruction.op == "stop_process" and result.ok and instruction.pid:
                    self.db.mark_process_stopped(instruction.pid)
            self._next_instruction()

        def err(exc: Exception) -> None:
            self._finish_decision(instruction, "failed", decision, str(exc), review_text)
            self._next_instruction()

        self._run(work, ok, err)

    def _finish_decision(
        self,
        instruction: Instruction,
        status: str,
        decision: str,
        reason: str,
        review_text: str | None,
        result: ExecResult | None = None,
    ) -> None:
        sid = self._instr_session or ""
        now = utc_now()
        record = CommandRecord(
            id=str(uuid.uuid4()),
            session_id=sid,
            turn_id=self._instr_turn_id,
            proposed_at=now,
            command=instruction.shell_text(),
            cwd=instruction.cwd or self.cwd,
            kind=instruction.op,
            status=status,
            decision=decision,
            decision_reason=reason or None,
            grok_review=review_text,
            exit_code=None if result is None else result.exit_code,
            stdout=None if result is None else result.stdout,
            stderr=None if result is None else result.stderr,
            started_at=now if result is not None else None,
            finished_at=now if result is not None else None,
            timeout_s=None if result is None else Settings.load(self.db).command_timeout,
        )
        self.db.add_command(record)
        self.commands_changed.emit()
        lines = [f"Command {decision}.", instruction.shell_text()]
        if reason:
            lines.append(reason)
        if result is not None:
            if result.timed_out:
                lines.append(result.error or "Timed out.")
            if result.exit_code is not None:
                lines.append(f"Exit code: {result.exit_code}")
            if result.stdout:
                lines.append("stdout:\n" + result.stdout)
            if result.stderr:
                lines.append("stderr:\n" + result.stderr)
        self.db.add_turn(
            sid,
            actor="system",
            kind="command_result",
            content="\n".join(lines),
            metadata={"requested_by": self._instr_agent},
            agent=self._instr_agent,
        )
        self.transcript_changed.emit()
        log.info("command %s %s %s", decision, status, instruction.op)

    def _review_command(self, instruction: Instruction, on_done) -> None:
        sid = self._instr_session or ""
        settings = Settings.load(self.db)
        messages = build_review_input(
            self.db.list_turns(sid),
            instruction.shell_text(),
            budget=settings.context_budget,
        )
        # A review is a one-shot. It does not resume the coding session,
        # and its session id is not the one End session reports.
        prompt = messages_to_prompt(messages)
        self.status_message.emit("Asking Grok to review the command…")

        def ok(result: RunResult) -> None:
            shown = result.display or result.text
            self.db.add_turn(
                sid,
                actor="grok",
                kind="refusal" if result.refused else "review",
                content=shown,
                visible_to_local=False,
            )
            self.transcript_changed.emit()
            on_done(result.text or shown, None)

        def err(exc: Exception) -> None:
            on_done(None, exc)

        self._run_grok(prompt, bind=False, on_ok=ok, on_err=err)

    def _approval_request(
        self,
        instruction: Instruction,
        warnings: list[str],
        *,
        blocked: bool,
        review: str | None,
        review_error: str | None,
        reason: str,
    ) -> ApprovalRequest:
        settings = Settings.load(self.db)
        return ApprovalRequest(
            op=instruction.op,
            command=instruction.command or instruction.shell_text(),
            cwd=instruction.cwd or self.cwd,
            path=instruction.path,
            file_content=instruction.content,
            warnings=warnings,
            blocked=blocked,
            review_text=review,
            review_error=review_error,
            allow_review=grok_available() and not blocked,
            reason=reason,
        )

    def _edited(self, instruction: Instruction, result: ApprovalResult) -> Instruction:
        if instruction.op in {"shell", "start_process"}:
            return Instruction(
                op=instruction.op,
                raw=result.command or "",
                command=result.command or "",
                cwd=result.cwd or instruction.cwd,
            )
        if instruction.op == "write_file":
            return Instruction(
                op="write_file",
                raw=instruction.raw,
                path=result.path or instruction.path,
                content=result.file_content if result.file_content is not None else (instruction.content or ""),
            )
        if instruction.op == "read_file":
            return Instruction(
                op="read_file",
                raw=instruction.raw,
                path=result.path or instruction.path,
            )
        return instruction

    def _request_note(self, kind: str) -> bool:
        if not self.accepting:
            self.status_message.emit("The session is ending. Nothing was stored.")
            return False
        session = self.current()
        if session is None:
            self.status_message.emit("Open a session first.")
            return False
        if session.status == "closing":
            self.status_message.emit("This session is already closing.")
            return False
        if kind == "prompt_grok" and not grok_available():
            self.status_message.emit(
                "grok was not found on PATH. Install Grok Build, then try again."
            )
            return False
        plan = shutdown_plan(self.db.list_turns(session.id))
        if kind == "summary":
            empty = "There is nothing in this session to summarise yet."
            job_kind = "make_summary"
            preview = "Create summary"
            label = "Summary"
        elif kind == "prompt_grok":
            empty = "There is nothing in this session to make a prompt from yet."
            job_kind = "make_prompt_grok"
            preview = "Create prompt with Grok"
            label = "Prompt"
        else:
            empty = "There is nothing in this session to make a prompt from yet."
            job_kind = "make_prompt"
            preview = "Create prompt"
            label = "Prompt"
        if plan == "skip":
            self.status_message.emit(empty)
            return False
        if plan == "note":
            if kind == "summary":
                self._store_manual_summary(session.id, NO_SUBSTANTIAL)
            else:
                self.status_message.emit("This session is too short to make a prompt from.")
            return True
        job = Job(kind=job_kind, session_id=session.id, label=preview)
        self._enqueue(job)
        if self._job is not job:
            self.status_message.emit(f"{label} queued. This session stays open.")
        return True

    def _reload_items(self, items: list[HistoryItem]) -> list[HistoryItem]:
        loaded: list[HistoryItem] = []
        for item in items:
            fresh = self._reload_item(item)
            if fresh is not None and fresh.content.strip():
                loaded.append(fresh)
        return loaded

    def _reload_item(self, item: HistoryItem) -> HistoryItem | None:
        if item.kind in {"question", "answer"} or item.kind in SESSION_ACTORS:
            turn = self.db.get_turn(item.source_id)
            if turn is None:
                return None
            return HistoryItem(
                key=item.key or f"turn:{turn.id}",
                kind=item.kind,
                actor=turn.actor,
                created_at=turn.created_at,
                content=turn.content,
                source_id=turn.id,
            )
        if item.kind == "summary":
            summary = self.db.get_summary(item.source_id)
            if summary is None:
                return None
            return HistoryItem(
                key=item.key or f"summary:{summary.id}",
                kind="summary",
                actor="local_llm",
                created_at=summary.created_at,
                content=summary.content,
                source_id=summary.id,
            )
        if item.kind in {"prompt", "conclusion"}:
            prompt = self.db.get_prompt(item.source_id)
            if prompt is None:
                return None
            return HistoryItem(
                key=item.key or f"prompt:{prompt.id}",
                kind="prompt",
                actor=prompt.author or "local_llm",
                created_at=prompt.created_at,
                content=prompt.content,
                source_id=prompt.id,
            )
        return None

    def _store_manual_summary(self, sid: str, summary: str) -> None:
        summary_text = normalise_summary(summary)
        self.db.add_summary(sid, summary_text)
        self.db.add_turn(
            sid,
            actor="local_llm",
            kind="summary",
            content=summary_text,
            visible_to_local=True,
        )
        self._emit_session()
        session = self.db.get_session(sid)
        if session is not None and session.status == "open":
            self.status_message.emit("Summary stored. This session stays open.")
        else:
            self.status_message.emit("Summary stored.")
        log.info("stored manual summary for %s", sid)

    def _add_model_reply(
        self,
        sid: str,
        text: str,
        author: "Agent | str",
        *,
        unmarked_kind: str = "message",
    ):
        """Store a model reply. A prompt record is written only for a closed prompt fence."""
        if isinstance(author, Agent):
            actor, handle = author.actor, author.handle
        else:
            actor = author if author in SESSION_ACTORS else "local_llm"
            handle = actor if actor in SESSION_ACTORS else "local"
        bodies = parse_prompts(text)
        turn = self.db.add_turn(
            sid,
            actor=actor,
            kind="prompt" if bodies else unmarked_kind,
            content=text,
            agent=handle,
        )
        for body in bodies:
            self.db.add_prompt(sid, normalise_prompt(body), author=actor)
        self.transcript_changed.emit()
        if bodies:
            self.status_message.emit(
                "Prompt stored." if len(bodies) == 1 else f"{len(bodies)} prompts stored."
            )
            log.info("stored %s prompt(s) for %s by %s", len(bodies), sid, actor)
        return turn

    def _start_manual_summary(self, sid: str) -> None:
        self.status_message.emit("Asking the local model for a summary…")
        session = self.db.get_session(sid)
        if session is None:
            self._finish_job()
            return
        settings = Settings.load(self.db)
        model = session.ollama_model if session.ollama_model else settings.ollama_model
        messages = summary_messages(self.db.list_turns(sid), cwd=self.cwd)
        client = OllamaClient(settings.ollama_url, settings.ollama_num_ctx)
        timeout = settings.summary_timeout

        def work() -> LLMReply:
            return _local_chat(client, model, messages, timeout)

        def ok(reply: LLMReply) -> None:
            self._report_trim(reply, model)
            if self.db.get_session(sid) is None:
                self._finish_job()
                return
            self._store_manual_summary(sid, normalise_summary(reply.text))
            self._finish_job()

        def err(exc: Exception) -> None:
            self.status_message.emit(f"Could not create a summary: {exc}")
            self._finish_job()

        self._run(work, ok, err)

    def _start_manual_prompt(self, sid: str) -> None:
        self.status_message.emit("Asking the local model for a prompt…")
        session = self.db.get_session(sid)
        if session is None:
            self._finish_job()
            return
        settings = Settings.load(self.db)
        model = session.ollama_model if session.ollama_model else settings.ollama_model
        messages = prompt_messages(self.db.list_turns(sid), cwd=self.cwd)
        client = OllamaClient(settings.ollama_url, settings.ollama_num_ctx)
        timeout = settings.summary_timeout

        def work() -> LLMReply:
            return _local_chat(client, model, messages, timeout)

        def ok(reply: LLMReply) -> None:
            self._report_trim(reply, model)
            if self.db.get_session(sid) is None:
                self._finish_job()
                return
            self._add_model_reply(sid, reply.text, "local_llm")
            if not parse_prompts(reply.text):
                self.status_message.emit(
                    "The reply was not marked as a prompt. No prompt was stored."
                )
            self._finish_job()

        def err(exc: Exception) -> None:
            self.status_message.emit(f"Could not create a prompt: {exc}")
            self._finish_job()

        self._run(work, ok, err)

    def _start_grok_prompt(self, sid: str) -> None:
        self.status_message.emit("Asking Grok for a prompt…")
        session = self.db.get_session(sid)
        if session is None:
            self._finish_job()
            return
        if not grok_available():
            self.status_message.emit(
                "grok was not found on PATH. Install Grok Build, then try again."
            )
            self._finish_job()
            return
        settings = Settings.load(self.db)
        messages = grok_prompt_messages(
            self.db.list_turns(sid),
            budget=settings.context_budget,
        )
        prompt = messages_to_prompt(messages)

        def ok(result: RunResult) -> None:
            if self.db.get_session(sid) is None:
                self._finish_job()
                return
            shown = result.display or result.text
            if result.refused:
                self.status_message.emit("Grok refused the request. Nothing was stored.")
                self._finish_job()
                return
            self._add_model_reply(sid, shown, "grok")
            if not parse_prompts(result.text or shown):
                self.status_message.emit(
                    "The reply was not marked as a prompt. No prompt was stored."
                )
            self._finish_job()

        def err(exc: Exception) -> None:
            self.status_message.emit(f"Could not create a prompt: {exc}")
            self._finish_job()

        self._run_grok(prompt, bind=True, on_ok=ok, on_err=err)

    # --- shutdown ----------------------------------------------------------

    def _start_end(self) -> None:
        job = self._job
        sid = job.session_id if job else None
        store_notes = True if job is None else job.store_notes
        if store_notes:
            self.shutdown_active.emit(True)
            self.shutdown_progress.emit("Ending the session…")
        if not sid:
            self._finish_job()
            return
        session = self.db.get_session(sid)
        if session is None or session.status == "closed":
            self._finish_job()
            return
        if not store_notes:
            self._close_without_notes(sid)
            self._finish_job()
            return
        self.db.update_session(sid, status="closing")
        self.sessions_changed.emit()
        turns = self.db.list_turns(sid)
        plan = shutdown_plan(turns)
        log.info("shutdown %s for %s", plan, sid)
        if plan == "skip":
            self.db.delete_session_if_empty(sid)
            if self.session_id == sid:
                self.session_id = None
            self._emit_session()
            self._finish_job()
            return
        if plan == "note":
            self._store_shutdown(sid, NO_SUBSTANTIAL)
            self._finish_job()
            return
        self._ask_summary(sid)

    def _ask_summary(self, sid: str) -> None:
        self.shutdown_progress.emit("Asking the local model for a summary…")
        settings = Settings.load(self.db)
        session = self.db.get_session(sid)
        model = session.ollama_model if session and session.ollama_model else settings.ollama_model
        messages = summary_messages(self.db.list_turns(sid), cwd=self.cwd)
        client = OllamaClient(settings.ollama_url, settings.ollama_num_ctx)
        timeout = settings.summary_timeout

        def work() -> LLMReply:
            return _local_chat(client, model, messages, timeout)

        def ok(reply: LLMReply) -> None:
            self._report_trim(reply, model)
            self._store_shutdown(sid, normalise_summary(reply.text))
            self._finish_job()

        def err(exc: Exception) -> None:
            self._store_shutdown(sid, f"Summary unavailable: {exc}")
            self._finish_job()

        self._run(work, ok, err)

    def _close_without_notes(self, sid: str) -> None:
        """Close the session and leave summaries and prompts unchanged."""
        turns = self.db.list_turns(sid)
        if not turns:
            self.db.delete_session_if_empty(sid)
            if self.session_id == sid:
                self.session_id = None
            self._emit_session()
            log.info("discarded empty session %s", sid)
            return
        self._note_grok_session(sid)
        self.db.mark_closed(sid)
        self._emit_session()
        self.status_message.emit("Session closed without a summary.")
        log.info("closed session %s without a summary", sid)

    def _store_shutdown(self, sid: str, summary: str) -> None:
        summary_text = normalise_summary(summary)
        self.db.add_summary(sid, summary_text)
        self.db.add_turn(
            sid,
            actor="local_llm",
            kind="summary",
            content=summary_text,
            visible_to_local=True,
        )
        self._note_grok_session(sid)
        self.db.mark_closed(sid)
        self._emit_session()
        log.info("closed session %s", sid)

    # --- Grok Build --------------------------------------------------------

    def grok_config_file(self):
        return config_path(self.db.path)

    def gemini_home(self) -> Path:
        """The app's own Gemini config folder, beside the database."""
        return ensure_gemini_home(gemini_home_dir(self.db.path.parent))

    def _grok_config_spec(self, prompt: str, *, bind: bool) -> RunSpec:
        """A Grok run from the stored Grok settings, for review and Create prompt."""
        config = load_config(self.grok_config_file())
        cwd = config.cwd.strip() or self.cwd
        resume = None
        new_id = None
        if bind and config.bound and config.session_id:
            resume = config.session_id
        elif bind and config.pending_session_id:
            new_id = config.pending_session_id
        extra = parse_extra_flags(config.extra_flags) if bind else []
        return RunSpec(
            cwd=cwd,
            prompt=prompt,
            resume_id=resume,
            new_session_id=new_id,
            model=config.model.strip() or None,
            always_approve=config.always_approve,
            output_format=config.output_format,
            extra_args=extra,
        )

    def _remember_grok(self, session_id: str, agent: Agent | None = None) -> None:
        """Keep grok-build.json on the newest Grok session, for Create prompt and a later launch."""
        path = self.grok_config_file()
        config = load_config(path)
        config.session_id = session_id
        config.bound = True
        config.pending_session_id = ""
        if agent is not None:
            session = self.db.get_session(agent.session_id)
            config.cwd = (session.cwd if session else "") or config.cwd or self.cwd
            if agent.model:
                config.model = agent.model
            config.always_approve = agent.always_approve
        elif not config.cwd:
            config.cwd = self.cwd
        save_config(config, path)

    def _note_grok_session(self, sid: str) -> None:
        """Write each CLI session id into the transcript, so it can be resumed by hand."""
        for agent in self.db.list_agents(sid):
            if agent.stateless or not agent.external_id:
                continue
            label = BACKENDS[agent.backend].label
            self.db.add_turn(
                sid,
                actor="system",
                kind="message",
                content=f"{label} session (@{agent.handle}): {agent.external_id}",
                agent="",
            )

    def _run_grok(self, prompt: str, *, bind: bool, on_ok, on_err) -> None:
        """One Grok run from the stored settings. Agents use _call_session_agent."""
        try:
            spec = self._grok_config_spec(prompt, bind=bind)
        except GrokBuildError as exc:
            on_err(exc)
            return
        self._stream_ticket += 1
        ticket = self._stream_ticket
        self.status_message.emit("Grok Build is running…")

        def on_update(snapshot: str) -> None:
            self._bridge.grok_chunk.emit(ticket, snapshot)

        def ok(result: RunResult) -> None:
            if bind and result.session_id:
                self._remember_grok(result.session_id)
            on_ok(result)

        def err(exc: Exception) -> None:
            session_id = getattr(exc, "session_id", None)
            if bind and session_id:
                self._remember_grok(str(session_id))
            on_err(exc)

        self._run(lambda: run_prompt(spec, on_update), ok, err)

    def _on_grok_chunk(self, ticket: int, snapshot: str) -> None:
        if ticket != self._stream_ticket or not snapshot:
            return
        self.grok_live.emit(snapshot)

    # --- workers -----------------------------------------------------------

    def _run(self, fn: Callable[[], object], on_ok: Callable, on_err: Callable) -> None:
        nested = self._nested is not None
        if self._calls and not nested:
            raise RuntimeError("A background call is already running.")
        self._ticket += 1
        ticket = self._ticket
        self._calls[ticket] = _Call(on_ok, on_err, nested)

        def work() -> None:
            try:
                result = fn()
                error = None
            except Exception as exc:  # noqa: BLE001 — returned to the GUI thread
                log.exception("background call failed")
                result = None
                error = exc
            _emit_bridge(self, "finished", ticket, result, error)

        threading.Thread(target=work, name="monitor-maid-job", daemon=True).start()

    def _on_worker(self, ticket: int, result: object, error: object) -> None:
        call = self._calls.pop(ticket, None)
        if call is None:
            return
        if not call.nested and self._nested is not None:
            # The caller ended before its tool call did. Finish the call first.
            self._deferred.append(lambda: self._deliver(call, result, error))
            return
        self._deliver(call, result, error)

    def _deliver(self, call: _Call, result: object, error: object) -> None:
        try:
            if error is not None:
                call.on_err(error)
            else:
                call.on_ok(result)
        except Exception as exc:  # noqa: BLE001 — keep the queue moving
            log.exception("job callback failed")
            sid = self._job.session_id if self._job else self.session_id
            self._notice(sid, f"Unexpected error: {exc}")
            if self.busy:
                self._finish_job()

    def _invalidate_worker(self) -> None:
        self._ticket += 1
        self._calls.clear()

    # --- MCP tools ---------------------------------------------------------

    def _ensure_mcp(self) -> McpServer | None:
        """Start the tool server on first use. None if it is off or cannot start."""
        if self.mcp is not None or self._mcp_failed:
            return self.mcp
        if os.environ.get("MONITOR_MAID_NO_MCP", "").strip() == "1":
            self._mcp_failed = True
            return None
        try:
            self.mcp = McpServer(self._mcp_handler)
        except OSError as exc:
            log.warning("MCP server did not start: %s", exc)
            self._mcp_failed = True
        return self.mcp

    def stop_mcp(self) -> None:
        if self.mcp is not None:
            self.mcp.stop()
            self.mcp = None
        for _caller, _name, _args, slot in self._tool_queue:
            slot.resolve(ToolResult("Monitor Maid is closing.", True))
        self._tool_queue = []

    def _mcp_handler(self, caller: Caller, name: str, args: dict) -> ToolResult:
        """Runs on an HTTP thread. Waits for the GUI thread to answer."""
        slot = _ToolSlot()
        _emit_bridge(self, "tool_call", caller, name, args, slot)
        if not slot.done.wait(TOOL_WAIT_S):
            return ToolResult("Monitor Maid did not finish this call in time.", True)
        return slot.result

    def _on_tool_call(self, caller: Caller, name: str, args: dict, slot: _ToolSlot) -> None:
        self._tool_queue.append((caller, name, dict(args or {}), slot))
        self._pump_tools()

    def _pump_tools(self) -> None:
        """Start queued tool calls one at a time. Claude may send several at once."""
        while self._nested is None and self._tool_queue:
            caller, name, args, slot = self._tool_queue.pop(0)
            try:
                self._start_tool(caller, name, args, slot)
            except Exception as exc:  # noqa: BLE001 — answer the caller, keep the job alive
                log.exception("tool %s failed to start", name)
                if self._nested is not None and self._nested.slot is slot:
                    self._nested.error = str(exc)
                    self._chain = []
                    self._end_nested()
                else:
                    slot.resolve(ToolResult(f"Monitor Maid failed: {exc}", True))

    def _start_tool(self, caller: Caller, name: str, args: dict, slot: _ToolSlot) -> None:
        sid = caller.session_id
        job = self._job
        if (
            job is None
            or job.session_id != sid
            or (sid, caller.handle) not in self._live_runs
        ):
            slot.resolve(ToolResult("This run is no longer active in Monitor Maid.", True))
            return
        if name == "list_agents":
            slot.resolve(ToolResult(self._roster(sid, caller.handle)))
            return
        if name == "delegate_to_local":
            task = str(args.get("task") or "").strip()
            target = str(args.get("agent") or "local").strip().lstrip("@") or "local"
            if not task:
                slot.resolve(ToolResult("Give the task to delegate.", True))
                return
            if target == caller.handle or not self._is_stateless(sid, target):
                slot.resolve(
                    ToolResult(
                        f"@{target} is not a local model in this session.\n"
                        + self._roster(sid, caller.handle),
                        True,
                    )
                )
                return
            self._begin_nested(caller, slot, name, target)
            self._gate(Step(handle=target, text=task, kind="route", source=caller.handle))
            return
        if name == "run_on_host":
            instruction = instruction_from_dict(args)
            self._begin_nested(caller, slot, name, "host")
            self._gate(
                Step(handle="host", text=instruction.shell_text(), kind="tool", source=caller.handle),
                run=lambda _step: self._begin_instructions(
                    sid, None, [instruction], self._end_chain, agent=caller.handle
                ),
            )
            return
        slot.resolve(ToolResult(f"Unknown tool {name!r}.", True))

    def _begin_nested(self, caller: Caller, slot: _ToolSlot, tool: str, target: str) -> None:
        sid = caller.session_id
        self._nested = _Nested(
            caller=caller,
            slot=slot,
            tool=tool,
            target=target,
            outer_chain=self._chain,
            turns_before=frozenset(t.id for t in self.db.list_turns(sid)),
            commands_before=frozenset(r.id for r in self.db.list_commands(sid)),
        )
        self._chain = []

    def _end_nested(self) -> None:
        """Answer the waiting caller, then carry on with the outer job."""
        nested = self._nested
        assert nested is not None
        self._nested = None
        self._chain = nested.outer_chain
        sid = nested.caller.session_id
        records = [
            r for r in self.db.list_commands(sid) if r.id not in nested.commands_before
        ]
        if nested.tool == "run_on_host":
            if records:
                text = _command_report(records)
                is_error = records[-1].status != "done"
            else:
                text = nested.error or "Nothing was run."
                is_error = True
        else:
            replies = [
                t
                for t in self.db.list_turns(sid)
                if t.id not in nested.turns_before
                and t.agent == nested.target
                and t.actor not in {"user", "system"}
                and t.kind in {"message", "prompt"}
            ]
            reply = strip_fences(replies[-1].content) if replies else ""
            if not reply and nested.error:
                text, is_error = nested.error, True
            else:
                text = (
                    f"@{nested.target} replied:\n{_clip_report(reply) or '(no text)'}\n\n"
                    f"Host commands:\n{_command_report(records, brief=True)}"
                )
                if nested.error:
                    text += f"\n\nNote: {nested.error}"
                is_error = False
        self.db.add_turn(
            sid,
            actor="system",
            kind="host_report",
            content=f"Returned to @{nested.caller.handle} from {nested.tool}:\n\n{text}",
            agent=nested.caller.handle,
        )
        self.transcript_changed.emit()
        nested.slot.resolve(ToolResult(text, is_error))
        deferred, self._deferred = self._deferred, []
        for callback in deferred:
            callback()
        self._pump_tools()

    def _report_trim(self, reply: LLMReply, model: str) -> None:
        if reply.trimmed:
            self.status_message.emit(f"{model}: {reply.trimmed}")

    def _is_stateless(self, sid: str, handle: str) -> bool:
        agent = self.db.get_agent(sid, handle)
        return agent is not None and agent.stateless

    def _roster(self, sid: str, me: str) -> str:
        lines = []
        for agent in self.db.list_agents(sid):
            line = f"- {agent.label()}"
            if agent.handle == me:
                line += " (you)"
            elif agent.stateless:
                line += " (local, free; use delegate_to_local)"
            lines.append(line)
        return "Agents in this session:\n" + "\n".join(lines)

    def _on_health(self, models: object, error: object) -> None:
        self._health_live = False
        if error is not None:
            kind = getattr(error, "kind", "offline")
            self.ollama_status.emit(str(kind))
            return
        self.ollama_status.emit("online")

    def _notice(self, sid: str | None, text: str) -> None:
        if not sid:
            self.status_message.emit(text)
            return
        self.db.add_turn(
            sid,
            actor="system",
            kind="error",
            content=text,
            visible_to_local=False,
        )
        self.transcript_changed.emit()
        self.status_message.emit(text.split("\n", 1)[0][:180])


# How much of each output a brief report keeps, for the agent that delegated.
_BRIEF_OUTPUT = 300


def _command_report(records: list[CommandRecord], *, brief: bool = False) -> str:
    """What the wrapper ran and what came back. Local prose is not included.

    A brief report keeps only the start of each output. It goes back to the
    agent that handed the work off, which pays for every character it reads.
    """
    if not records:
        return "No host command was run."
    chunks = []
    for index, record in enumerate(records, start=1):
        lines = [f"Result {index}", f"status: {record.status}"]
        if record.decision:
            lines.append(f"decision: {record.decision}")
        if record.command:
            label = "not run" if record.status in {"rejected", "blocked"} else "ran"
            lines.append(f"{label}: {record.command}")
        if record.exit_code is not None:
            lines.append(f"exit code: {record.exit_code}")
        elif record.status in {"rejected", "blocked"}:
            lines.append("exit code: not run")
        if record.decision_reason:
            lines.append(f"note: {record.decision_reason}")
        for name, output in (("stdout", record.stdout), ("stderr", record.stderr)):
            if output:
                clipped = _clip_brief(output) if brief else _clip_report(output)
                lines.append(f"{name}:\n" + clipped)
        chunks.append("\n".join(lines))
    return "\n\n".join(chunks)


def _clip_report(text: str) -> str:
    cleaned = text.rstrip()
    if len(cleaned) <= 6000:
        return cleaned
    return cleaned[:6000] + "\n…(truncated)"


def _clip_brief(text: str) -> str:
    cleaned = text.rstrip()
    if len(cleaned) <= _BRIEF_OUTPUT:
        return cleaned
    return (
        cleaned[:_BRIEF_OUTPUT]
        + f"\n…({len(cleaned)} characters in all. The agent that ran this read all of it.)"
    )


def _local_chat(client: OllamaClient, model: str, messages: list[dict], timeout: float) -> LLMReply:
    """One Ollama chat, trimmed to fit the model's context. Runs on a worker thread."""
    fitted, note = fit_messages(messages, client.context_size(model))
    reply = client.chat(model, fitted, timeout)
    return replace(reply, trimmed=note) if note else reply


def _emit_bridge(orchestrator: Orchestrator, name: str, *args) -> None:
    """Emit a worker signal unless the window is already gone.

    A health probe can outlive the window: Ollama's connect timeout is longer
    than an empty-session quit. Touching a deleted QObject raises RuntimeError,
    which pytest reports even after the test has passed.
    """
    if not orchestrator._background:
        return
    try:
        signal = getattr(orchestrator._bridge, name)
        signal.emit(*args)
    except RuntimeError:
        return


def _ollama_message(exc: Exception, url: str, model: str) -> str:
    kind = getattr(exc, "kind", "")
    if kind == "offline":
        return (
            f"Could not reach Ollama at {url}. "
            "Start it with `ollama serve`, then press Retry."
        )
    if kind == "model_missing":
        return (
            f"{exc}\nThis session is still set to {model}. "
            "Press Retry after saving an installed model in Settings."
        )
    if kind == "timeout":
        return f"Ollama timed out. {exc}\nPress Retry to try the same message again."
    if isinstance(exc, OllamaError):
        return f"Local model error: {exc}"
    return f"Local model error: {exc}"
