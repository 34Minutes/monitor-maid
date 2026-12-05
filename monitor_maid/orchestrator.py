"""Serial session controller.

Worker threads only perform network and process work. They never touch
SQLite or widgets. Results are applied on the GUI thread, one job at a time,
so a fast second message cannot land in the middle of an earlier reply.

Grok text is stored with visible_to_local=0. Command results that the local
model is allowed to see never include Grok's review.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from monitor_maid.config import Settings
from monitor_maid.context import (
    build_local_messages,
    build_review_input,
    compose_selection_prompt,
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
from monitor_maid.claude_build import (
    ClaudeBuildError,
    config_path as claude_config_path,
    load_config as load_claude_config,
    run_prompt as run_claude_prompt,
    save_config as save_claude_config,
)
from monitor_maid.instructions import parse_instructions, parse_prompts, parse_relays, scrub_relay
from monitor_maid.models import (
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
)
from monitor_maid.ollama_client import OllamaClient, OllamaError
from monitor_maid.prompts import INTERACT_ASK, interact_result_prompt
from monitor_maid.policy import (
    apply_review_to_plan,
    assess_instruction,
    compile_denylist,
    escapes_cwd,
    parse_verdict,
    plan_approval,
    plan_relay,
)

log = logging.getLogger("monitor_maid.orchestrator")


class _Bridge(QObject):
    finished = pyqtSignal(int, object, object)
    health = pyqtSignal(object, object)
    # ticket, chat text so far. Emitted from the grok reader thread.
    grok_chunk = pyqtSignal(int, str)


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
        self._stream_ticket = 0
        self._ticket = 0
        self._worker_live = False
        self._health_live = False
        self._background = True
        self._cb_ok: Callable | None = None
        self._cb_err: Callable | None = None
        self._grok_gen = 0
        self._retry_kinds: set[str] = set()
        self._retry_session: str | None = None
        self._instrs: list[Instruction] = []
        self._instr_i = 0
        self._instr_session: str | None = None
        self._instr_turn_id: str | None = None
        self._after_instr: Callable[[], None] | None = None
        self._relays = []
        self._relay_i = 0
        self._relay_session: str | None = None
        self._after_relays: Callable[[], None] | None = None
        self._review_text: str | None = None
        self._interact_rounds = 0
        self._retry_agent: dict | None = None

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
            grok_relay_mode=settings.default_grok_relay_mode,
            grok_relay_limit=settings.default_grok_relay_limit,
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
        self._retry_kinds.clear()
        self._emit_session()

    def clear_session(self) -> None:
        """Leave the window with no local session selected."""
        self.session_id = None
        self.cwd = self.launch_cwd
        self._retry_kinds.clear()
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
        session = self.current()
        if session is None:
            return
        fields: dict = {"grok_relay_mode": mode}
        if limit is not None:
            fields["grok_relay_limit"] = max(0, int(limit))
        self.db.update_session(session.id, **fields)
        settings = Settings.load(self.db)
        settings.default_grok_relay_mode = mode
        if limit is not None:
            settings.default_grok_relay_limit = max(0, int(limit))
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
        settings = Settings.load(self.db)
        if settings.ollama_model != cleaned:
            settings.ollama_model = cleaned
            settings.save(self.db)
        if changed:
            self.session_changed.emit()

    def submit_local(self, text: str) -> bool:
        cleaned = text.strip()
        if not cleaned or not self._can_submit():
            return False
        self._enqueue(Job(kind="local", local_text=cleaned))
        return True

    def submit_grok(self, text: str) -> bool:
        cleaned = text.strip()
        if not cleaned or not self._can_submit():
            return False
        self._enqueue(Job(kind="grok", grok_text=cleaned, allow_relay=False))
        return True

    def submit_agent(
        self,
        text: str,
        *,
        backend: str,
        model: str,
        resume_id: str | None,
        new_session_id: str | None,
        always_approve: bool,
        cwd: str,
        lane: int,
    ) -> bool:
        """Send one box to Grok or Claude. The wrapper session stores the turn."""
        cleaned = text.strip()
        if backend not in {"grok", "claude"} or not cleaned or not self._can_submit():
            return False
        self._enqueue(
            Job(
                kind=backend,
                grok_text=cleaned,
                allow_relay=False,
                agent=backend,
                agent_model=model,
                agent_resume=resume_id or None,
                agent_new_id=new_session_id or None,
                agent_approve=always_approve,
                agent_cwd=cwd,
                lane=lane,
            )
        )
        return True

    def submit_both(self, local_text: str, grok_text: str) -> bool:
        local_clean = local_text.strip()
        grok_clean = grok_text.strip()
        if not local_clean and not grok_clean:
            return False
        if not self._can_submit():
            return False
        if local_clean and grok_clean:
            self._enqueue(
                Job(kind="both", local_text=local_clean, grok_text=grok_clean, allow_relay=False)
            )
        elif local_clean:
            self._enqueue(Job(kind="local", local_text=local_clean))
        else:
            self._enqueue(Job(kind="grok", grok_text=grok_clean, allow_relay=False))
        return True

    def submit_selection_local(self, items: list[HistoryItem], question: str) -> bool:
        if not items or not self._can_submit():
            return False
        self._enqueue(
            Job(kind="local", local_text=compose_selection_prompt(items, question, for_local=True))
        )
        return True

    def submit_selection_grok(self, items: list[HistoryItem], question: str) -> bool:
        if not items or not self._can_submit():
            return False
        self._enqueue(
            Job(
                kind="grok",
                grok_text=compose_selection_prompt(items, question),
                allow_relay=False,
            )
        )
        return True

    def submit_interact(self) -> bool:
        """Ask Grok for a local task, run host commands, and return only those results.

        One click may repeat that round trip until Grok sends no task, or until
        the session's Forward N is reached. N is read again before each round.
        """
        if self.current() is None:
            self.status_message.emit("Open a local session first.")
            return False
        if not grok_available():
            self.status_message.emit(
                "grok was not found on PATH. Install Grok Build, then try again."
            )
            return False
        if not self._can_submit():
            return False
        self._enqueue(Job(kind="interact", allow_relay=False))
        return True

    def retry_last(self) -> bool:
        if not self._retry_kinds or not self._can_submit():
            return False
        if self._retry_session != self.session_id:
            return False
        if "local" in self._retry_kinds and "grok" in self._retry_kinds:
            kind = "both"
        elif "local" in self._retry_kinds:
            kind = "local"
        else:
            kind = "grok"
        extra = {} if kind == "local" else dict(self._retry_agent or {})
        self._retry_kinds.clear()
        self._enqueue(Job(kind=f"{kind}_retry", session_id=self._retry_session, **extra))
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
        self._background = False
        self.db.set_running(False, self.session_id)

    def check_ollama(self) -> None:
        if self._health_live:
            return
        self._health_live = True
        settings = Settings.load(self.db)
        client = OllamaClient(settings.ollama_url)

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
            text = job.local_text or job.grok_text or job.kind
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
            elif job.kind == "local_retry":
                self._start_local(job.session_id or "", self._finish_job)
            elif job.kind == "grok_retry":
                self._start_grok(
                    job.session_id or "",
                    self._finish_job,
                    allow_relay=False,
                    reply_kind="message",
                )
            elif job.kind == "both_retry":
                self._start_local(job.session_id or "", self._then_grok)
            elif job.kind == "interact":
                self._start_interact(job.session_id or "")
            elif job.kind in {"grok", "claude"}:
                self._prepare_turns(job)
                self._start_grok(
                    job.session_id or "",
                    self._finish_job,
                    allow_relay=job.allow_relay,
                    reply_kind=job.reply_kind,
                )
            elif job.kind == "local":
                self._prepare_turns(job)
                self._start_local(job.session_id or "", self._finish_job)
            elif job.kind == "both":
                self._prepare_turns(job)
                self._start_local(job.session_id or "", self._then_grok)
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

    def _prepare_turns(self, job: Job) -> None:
        sid = job.session_id
        if not sid:
            return
        if job.local_text:
            self.db.add_turn(
                sid,
                actor="user",
                kind="message",
                content=job.local_text,
                visible_to_local=True,
                metadata={"channel": "local"},
            )
        if job.grok_text:
            channel = job.agent if job.agent in {"grok", "claude"} else "grok"
            metadata: dict = {"channel": channel}
            if job.agent_model:
                metadata["model"] = job.agent_model
            self.db.add_turn(
                sid,
                actor="user",
                kind="message",
                content=job.grok_text,
                visible_to_local=False,
                metadata=metadata,
            )
        self.transcript_changed.emit()
        self.sessions_changed.emit()

    def _finish_job(self) -> None:
        job = self._job
        self._job = None
        self._instrs = []
        self._after_instr = None
        self._relays = []
        self._after_relays = None
        self._grok_gen += 1
        self.busy = False
        self.busy_changed.emit(False)
        self.shutdown_active.emit(False)
        self._emit_queue()
        callback = job.on_done if job else None
        if self.queue:
            self._pump()
        if callback:
            callback()

    def _then_grok(self) -> None:
        sid = self._job.session_id if self._job else None
        if not sid:
            self._finish_job()
            return
        self._start_grok(sid, self._finish_job, allow_relay=False, reply_kind="message")

    # --- model calls -------------------------------------------------------

    def _start_local(self, sid: str, on_complete: Callable[[], None]) -> None:
        settings = Settings.load(self.db)
        session = self.db.get_session(sid)
        model = (session.ollama_model if session and session.ollama_model else settings.ollama_model)
        messages = build_local_messages(self.db.list_turns(sid), cwd=self.cwd)
        client = OllamaClient(settings.ollama_url)
        timeout = settings.ollama_timeout
        self.status_message.emit(f"Waiting for the local model ({model})…")

        def work() -> LLMReply:
            return client.chat(model, messages, timeout)

        def ok(reply: LLMReply) -> None:
            self._retry_kinds.discard("local")
            turn = self._add_model_reply(sid, reply.text, "local_llm")
            self._begin_instructions(sid, turn.id, reply.text, on_complete)

        def err(exc: Exception) -> None:
            self._retry_kinds.add("local")
            self._retry_session = sid
            self._notice(sid, _ollama_message(exc, settings.ollama_url, model))
            on_complete()

        self._run(work, ok, err)

    def _start_grok(
        self,
        sid: str,
        on_complete: Callable[[], None],
        *,
        allow_relay: bool,
        reply_kind: str,
        gen: int | None = None,
        prompt: str | None = None,
        offer_followup: bool = True,
    ) -> None:
        if gen is None:
            self._grok_gen += 1
            gen = self._grok_gen
        if gen != self._grok_gen:
            return
        self._capture_retry_agent()
        text = prompt if prompt is not None else self._latest_grok_prompt(sid)
        if not text.strip():
            self._notice(sid, "There was no prompt to send to Grok Build.")
            on_complete()
            return
        # The Grok Build session already holds earlier turns. Send only the
        # new prompt, then resume that session id on the next Ask Grok.
        self._run_grok(
            text,
            bind=True,
            on_ok=lambda result: self._apply_grok_reply(
                sid,
                result,
                gen=gen,
                allow_relay=allow_relay,
                reply_kind=reply_kind,
                offer_followup=offer_followup,
                on_complete=on_complete,
            ),
            on_err=lambda exc: self._grok_failed(sid, exc, gen, on_complete),
        )

    def _apply_grok_reply(
        self,
        sid: str,
        result: RunResult,
        *,
        gen: int,
        allow_relay: bool,
        reply_kind: str,
        offer_followup: bool,
        on_complete: Callable[[], None],
    ) -> None:
        if gen != self._grok_gen:
            return
        self._retry_kinds.discard("grok")
        if result.session_id and self._retry_agent:
            self._retry_agent["agent_resume"] = result.session_id
            self._retry_agent["agent_new_id"] = None
        shown = result.display or result.text
        if result.refused:
            self.db.add_turn(
                sid,
                actor=self._agent_backend(),
                kind="refusal",
                content=shown or f"{self._agent_label()} refused the request.",
                visible_to_local=False,
            )
            self.transcript_changed.emit()
            self.status_message.emit(
                f"{self._agent_label()} refused the request. Nothing was forwarded."
            )
            on_complete()
            return
        self._add_model_reply(sid, shown, self._agent_backend(), unmarked_kind=reply_kind)
        label = self._agent_label()
        if result.session_id:
            self.status_message.emit(f"{label} session {result.session_id}")
        else:
            self.status_message.emit(
                f"{label} finished without a session id. Use streaming output to capture one."
            )
        if offer_followup and result.session_id:
            self.follow_up.emit(result.session_id)
        if not allow_relay:
            on_complete()
            return
        blocks = [block for block in parse_relays(result.text or shown) if scrub_relay(block.text)]
        if not blocks:
            on_complete()
            return
        self._relays = blocks
        self._relay_i = 0
        self._relay_session = sid
        self._after_relays = on_complete
        self._next_relay()

    def _grok_failed(
        self,
        sid: str,
        exc: Exception,
        gen: int,
        on_complete: Callable[[], None],
    ) -> None:
        if gen != self._grok_gen:
            return
        self._retry_kinds.add("grok")
        self._retry_session = sid
        partial = getattr(exc, "text", "") or ""
        if partial.strip():
            self._add_model_reply(sid, partial, "grok")
        self._notice(sid, f"{self._agent_label()} request failed: {exc}")
        on_complete()

    def _begin_instructions(
        self,
        sid: str,
        turn_id: str,
        text: str,
        on_complete: Callable[[], None],
    ) -> None:
        found = parse_instructions(text)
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
            visible_to_local=True,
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

    # --- interact ----------------------------------------------------------

    def _start_interact(self, sid: str) -> None:
        self._interact_rounds = 0
        limit = self._interact_limit(sid)
        if limit <= 0:
            self.status_message.emit(
                "Interact limit is 0. Raise Forward N to allow a round trip."
            )
            self._finish_job()
            return
        self._interact_prompt(sid, INTERACT_ASK, deliver_only=False)

    def _interact_limit(self, sid: str) -> int:
        session = self.db.get_session(sid)
        if session is None:
            return 0
        return max(0, int(session.grok_relay_limit))

    def _interact_prompt(self, sid: str, prompt: str, *, deliver_only: bool) -> None:
        limit = self._interact_limit(sid)
        if deliver_only:
            self.status_message.emit(
                f"Sending command results to Grok ({self._interact_rounds}/{limit})…"
            )
        else:
            self.status_message.emit(
                f"Asking Grok for a local task ({self._interact_rounds + 1}/{limit})…"
            )
        self.db.add_turn(
            sid,
            actor="user",
            kind="message",
            content=prompt,
            visible_to_local=False,
            metadata={"channel": "grok", "interact": True},
        )
        self.transcript_changed.emit()
        before = {turn.id for turn in self.db.list_turns(sid)}

        def done() -> None:
            reply = self._newest_actor_text(sid, before, "grok")
            if reply is None:
                self.status_message.emit("Interact stopped because Grok did not reply.")
                self._finish_job()
                return
            if deliver_only:
                self.status_message.emit("Command results were sent to Grok. Interact finished.")
                self._finish_job()
                return
            task = _closed_relay(reply)
            if not task:
                self.status_message.emit("Grok has no further task for the local model.")
                self._finish_job()
                return
            limit_now = self._interact_limit(sid)
            if self._interact_rounds >= limit_now:
                self.status_message.emit(
                    f"Interact stopped after {self._interact_rounds} round trips. "
                    "Grok's next task was not sent."
                )
                self._finish_job()
                return
            self._interact_rounds += 1
            self._interact_run_local(sid, task)

        self._start_grok(
            sid,
            done,
            allow_relay=False,
            reply_kind="message",
            prompt=prompt,
            offer_followup=False,
        )

    def _interact_run_local(self, sid: str, task: str) -> None:
        limit = self._interact_limit(sid)
        self.status_message.emit(
            f"Local model is working on Grok's task ({self._interact_rounds}/{limit})…"
        )
        self.db.add_turn(
            sid,
            actor="user",
            kind="relay",
            content=task,
            visible_to_local=True,
            metadata={"channel": "local", "relay": True, "interact": True},
        )
        self.transcript_changed.emit()
        before_commands = {record.id for record in self.db.list_commands(sid)}
        before_turns = {turn.id for turn in self.db.list_turns(sid)}

        def done() -> None:
            replied = self._newest_actor_text(sid, before_turns, "local_llm") is not None
            if not replied:
                self.status_message.emit("The local model did not reply. Interact stopped.")
                self._finish_job()
                return
            records = [
                record
                for record in self.db.list_commands(sid)
                if record.id not in before_commands
            ]
            report = _command_report(records)
            limit_now = self._interact_limit(sid)
            final = self._interact_rounds >= limit_now
            self._interact_prompt(
                sid,
                interact_result_prompt(report, final=final),
                deliver_only=final,
            )

        self._start_local(sid, done)

    def _newest_actor_text(self, sid: str, before_ids: set[str], actor: str) -> str | None:
        for turn in reversed(self.db.list_turns(sid)):
            if turn.id in before_ids:
                continue
            if turn.actor == actor:
                return turn.content
        return None

    # --- relays ------------------------------------------------------------

    def _next_relay(self) -> None:
        if self._relay_i >= len(self._relays):
            callback = self._after_relays or self._finish_job
            self._relays = []
            self._after_relays = None
            callback()
            return
        block = self._relays[self._relay_i]
        self._relay_i += 1
        text = scrub_relay(block.text)
        sid = self._relay_session or ""
        if not text:
            self._next_relay()
            return
        session = self.db.get_session(sid)
        if session is None:
            self._next_relay()
            return
        decision = plan_relay(
            session.grok_relay_mode,
            session.grok_relay_used,
            session.grok_relay_limit,
            partial=block.partial,
        )
        if decision == "auto":
            self.db.update_session(sid, grok_relay_used=session.grok_relay_used + 1)
            self.session_changed.emit()
            self._inject_relay(sid, text)
            return
        warnings = []
        if block.partial:
            warnings.append("This suggestion was not closed with a fence. It will not be sent automatically.")
        self.hooks.open_forward(
            ForwardRequest(text=text, partial=block.partial, warnings=warnings),
            lambda accepted, sid=sid, text=text: self._on_forward(sid, text, accepted),
        )

    def _on_forward(self, sid: str, text: str, accepted: bool) -> None:
        if not accepted:
            self._notice(sid, "A suggested follow-up was not sent to the local model.")
            self._next_relay()
            return
        self._inject_relay(sid, text)

    def _inject_relay(self, sid: str, text: str) -> None:
        self.db.add_turn(
            sid,
            actor="user",
            kind="relay",
            content=text,
            visible_to_local=True,
            metadata={"channel": "local", "relay": True},
        )
        self.transcript_changed.emit()
        self._start_local(sid, self._next_relay)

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
        job = Job(kind=job_kind, session_id=session.id, local_text=preview)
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
        if item.kind in {"question", "answer", "grok"}:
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
        author: str,
        *,
        unmarked_kind: str = "message",
    ):
        """Store a model reply. A prompt record is written only for a closed prompt fence."""
        bodies = parse_prompts(text)
        stored_author = author if author in {"grok", "claude"} else "local_llm"
        turn = self.db.add_turn(
            sid,
            actor=stored_author,
            kind="prompt" if bodies else unmarked_kind,
            content=text,
            visible_to_local=stored_author == "local_llm",
        )
        for body in bodies:
            self.db.add_prompt(sid, normalise_prompt(body), author=stored_author)
        self.transcript_changed.emit()
        if bodies:
            self.status_message.emit(
                "Prompt stored." if len(bodies) == 1 else f"{len(bodies)} prompts stored."
            )
            log.info("stored %s prompt(s) for %s by %s", len(bodies), sid, stored_author)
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
        client = OllamaClient(settings.ollama_url)
        timeout = settings.summary_timeout

        def work() -> LLMReply:
            return client.chat(model, messages, timeout)

        def ok(reply: LLMReply) -> None:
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
        client = OllamaClient(settings.ollama_url)
        timeout = settings.summary_timeout

        def work() -> LLMReply:
            return client.chat(model, messages, timeout)

        def ok(reply: LLMReply) -> None:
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
        client = OllamaClient(settings.ollama_url)
        timeout = settings.summary_timeout

        def work() -> LLMReply:
            return client.chat(model, messages, timeout)

        def ok(reply: LLMReply) -> None:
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

    def _latest_grok_prompt(self, sid: str) -> str:
        for turn in reversed(self.db.list_turns(sid)):
            if turn.actor == "user" and not turn.visible_to_local:
                return turn.content
        return ""

    def _agent_backend(self) -> str:
        job = self._job
        if job and job.agent == "claude":
            return "claude"
        return "grok"

    def _agent_label(self) -> str:
        return "Claude" if self._agent_backend() == "claude" else "Grok Build"

    def _capture_retry_agent(self) -> None:
        job = self._job
        if job is None or job.agent not in {"grok", "claude"}:
            return
        self._retry_agent = {
            "agent": job.agent,
            "agent_model": job.agent_model,
            "agent_resume": job.agent_resume,
            "agent_new_id": job.agent_new_id,
            "agent_approve": job.agent_approve,
            "agent_cwd": job.agent_cwd,
            "lane": job.lane,
        }

    def _spec_for(self, prompt: str, *, bind: bool) -> RunSpec:
        job = self._job
        if job and job.agent in {"grok", "claude"}:
            resume = job.agent_resume if bind and job.agent_resume else None
            new_id = None if resume else (job.agent_new_id if bind else None)
            if job.agent == "claude":
                from monitor_maid.claude_build import RunSpec as ClaudeSpec

                return ClaudeSpec(
                    cwd=(job.agent_cwd or self.cwd).strip(),
                    prompt=prompt,
                    resume_id=resume,
                    new_session_id=new_id,
                    model=job.agent_model.strip() or None,
                    always_approve=job.agent_approve,
                )
            return RunSpec(
                cwd=(job.agent_cwd or self.cwd).strip(),
                prompt=prompt,
                resume_id=resume,
                new_session_id=new_id,
                model=job.agent_model.strip() or None,
                always_approve=job.agent_approve,
                output_format="streaming-json",
            )
        config = load_config(self.grok_config_file())
        cwd = config.cwd.strip() or self.cwd
        resume = None
        new_id = None
        if bind and config.bound and config.session_id:
            resume = config.session_id
        elif bind and config.pending_session_id:
            new_id = config.pending_session_id
        try:
            extra = parse_extra_flags(config.extra_flags) if bind else []
        except GrokBuildError:
            extra = []
            if bind:
                raise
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

    def _remember_session(self, session_id: str) -> None:
        job = self._job
        if job and job.agent == "claude":
            path = claude_config_path(self.db.path)
            config = load_claude_config(path)
            config.session_id = session_id
            config.bound = True
            config.pending_session_id = ""
            if job.agent_cwd:
                config.cwd = job.agent_cwd
            if job.agent_model:
                config.model = job.agent_model
            config.always_approve = job.agent_approve
            save_claude_config(config, path)
            return
        path = self.grok_config_file()
        config = load_config(path)
        config.session_id = session_id
        config.bound = True
        config.pending_session_id = ""
        if job and job.agent == "grok":
            if job.agent_cwd:
                config.cwd = job.agent_cwd
            if job.agent_model:
                config.model = job.agent_model
            config.always_approve = job.agent_approve
        elif not config.cwd:
            config.cwd = self.cwd
        save_config(config, path)

    def _note_grok_session(self, sid: str) -> None:
        config = load_config(self.grok_config_file())
        if not config.bound or not config.session_id:
            return
        self.db.add_turn(
            sid,
            actor="system",
            kind="message",
            content=f"Grok Build session: {config.session_id}",
            visible_to_local=True,
        )
        claude = load_claude_config(claude_config_path(self.db.path))
        if claude.bound and claude.session_id:
            self.db.add_turn(
                sid,
                actor="system",
                kind="message",
                content=f"Claude session: {claude.session_id}",
                visible_to_local=True,
            )

    def _run_grok(self, prompt: str, *, bind: bool, on_ok, on_err) -> None:
        try:
            spec = self._spec_for(prompt, bind=bind)
        except (GrokBuildError, ClaudeBuildError) as exc:
            on_err(exc)
            return
        self._stream_ticket += 1
        ticket = self._stream_ticket
        claude = self._agent_backend() == "claude"
        self.status_message.emit("Claude is running…" if claude else "Grok Build is running…")

        def on_update(snapshot: str) -> None:
            self._bridge.grok_chunk.emit(ticket, snapshot)

        def work() -> RunResult:
            if claude:
                return run_claude_prompt(spec, on_update)
            return run_prompt(spec, on_update)

        def ok(result: RunResult) -> None:
            if bind and result.session_id:
                self._remember_session(result.session_id)
            on_ok(result)

        def err(exc: Exception) -> None:
            session_id = getattr(exc, "session_id", None)
            if bind and session_id:
                self._remember_session(str(session_id))
            on_err(exc)

        self._run(work, ok, err)

    def _on_grok_chunk(self, ticket: int, snapshot: str) -> None:
        if ticket != self._stream_ticket or not snapshot:
            return
        self.grok_live.emit(snapshot)

    # --- workers -----------------------------------------------------------

    def _run(self, fn: Callable[[], object], on_ok: Callable, on_err: Callable) -> None:
        if self._worker_live:
            raise RuntimeError("A background call is already running.")
        self._ticket += 1
        ticket = self._ticket
        self._worker_live = True
        self._cb_ok = on_ok
        self._cb_err = on_err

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
        if ticket != self._ticket:
            return
        self._worker_live = False
        on_ok = self._cb_ok
        on_err = self._cb_err
        self._cb_ok = None
        self._cb_err = None
        try:
            if error is not None:
                if on_err:
                    on_err(error)
            elif on_ok:
                on_ok(result)
        except Exception as exc:  # noqa: BLE001 — keep the queue moving
            log.exception("job callback failed")
            sid = self._job.session_id if self._job else self.session_id
            self._notice(sid, f"Unexpected error: {exc}")
            if self.busy:
                self._finish_job()

    def _invalidate_worker(self) -> None:
        self._ticket += 1
        self._worker_live = False
        self._cb_ok = None
        self._cb_err = None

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


def _closed_relay(text: str) -> str:
    """First closed maid-to-local fence. An unclosed fence is not a task."""
    for block in parse_relays(text):
        if block.partial:
            continue
        cleaned = scrub_relay(block.text)
        if cleaned:
            return cleaned
    return ""


def _command_report(records: list[CommandRecord]) -> str:
    """What the wrapper ran and what came back. Local prose is not included."""
    if not records:
        return "No host command was run."
    chunks = []
    for index, record in enumerate(records, start=1):
        lines = [f"Result {index}", f"status: {record.status}"]
        if record.decision:
            lines.append(f"decision: {record.decision}")
        if record.command:
            lines.append(f"ran: {record.command}")
        if record.exit_code is not None:
            lines.append(f"exit code: {record.exit_code}")
        elif record.status in {"rejected", "blocked"}:
            lines.append("exit code: not run")
        if record.decision_reason:
            lines.append(f"note: {record.decision_reason}")
        if record.stdout:
            lines.append("stdout:\n" + _clip_report(record.stdout))
        if record.stderr:
            lines.append("stderr:\n" + _clip_report(record.stderr))
        chunks.append("\n".join(lines))
    return "\n\n".join(chunks)


def _clip_report(text: str) -> str:
    cleaned = text.rstrip()
    if len(cleaned) <= 6000:
        return cleaned
    return cleaned[:6000] + "\n…(truncated)"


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
