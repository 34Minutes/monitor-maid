"""Plain records shared by the database, the orchestrator, and the UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


NO_SUBSTANTIAL = "No substantial discussion."

ACTORS = ("user", "local_llm", "grok", "claude", "gemini", "system")
# Actors whose CLI keeps its own conversation (Grok Build, Claude Code, Gemini CLI).
SESSION_ACTORS = frozenset({"grok", "claude", "gemini"})
# Display names of those actors.
ACTOR_NAMES = {"grok": "Grok", "claude": "Claude", "gemini": "Gemini"}
EXECUTION_MODES = ("manual", "auto_n", "automatic")
MODE_LABELS = {
    "manual": "Manual approval",
    "auto_n": "Auto up to N, then manual",
    "automatic": "Fully automatic",
}


def display_actor(
    actor: str,
    kind: str,
    visible_to_local: bool,
    metadata: dict | None = None,
    agent: str = "",
) -> str:
    meta = metadata or {}
    if meta.get("seed"):
        source = str(meta.get("source_kind") or "")
        if source == "summary":
            return "Carried summary"
        if source in {"prompt", "conclusion"}:
            return "Carried prompt"
        if source == "grok":
            return "Carried note"
        if source == "answer" or actor == "local_llm":
            return "Earlier reply"
        if source == "question":
            return "Earlier question"
        return "Carried in"
    if kind == "summary":
        return "Summary"
    if kind in {"prompt", "conclusion"}:
        return "Prompt"
    if kind == "command_result":
        return f"Host (@{agent})" if agent and agent != "local" else "Host"
    if kind == "host_report":
        return f"Host → @{agent}" if agent else "Host"
    if actor == "user" and kind == "relay" and meta.get("from"):
        return f"@{meta['from']} → @{agent or meta.get('to') or 'local'}"
    if kind in {"review", "verification", "refusal"} and actor == "grok":
        return "Grok"
    if (actor == "local_llm" or actor in SESSION_ACTORS) and agent and agent != "local" and agent not in SESSION_ACTORS:
        return f"@{agent}"
    if actor in ACTOR_NAMES:
        return ACTOR_NAMES[actor]
    if actor == "user" and kind == "relay":
        return "You → local model"
    if actor == "user" and agent and agent != "local":
        if agent in ACTOR_NAMES:
            return f"You → {ACTOR_NAMES[agent]}"
        return f"You → @{agent}"
    if actor == "user" and not visible_to_local and not agent:
        channel = str(meta.get("channel") or "")
        if channel in ACTOR_NAMES:
            return f"You → {ACTOR_NAMES[channel]}"
        return "You → Grok"
    if actor == "user":
        return "You"
    if actor == "local_llm":
        return "Local model"
    if actor == "system":
        return "Host"
    return actor


@dataclass
class Session:
    id: str
    title: str
    created_at: str
    updated_at: str
    closed_at: str | None
    status: str
    execution_mode: str
    auto_limit: int
    auto_used: int
    route_mode: str
    route_limit: int
    route_used: int
    monitor_mode: bool
    ollama_model: str | None
    cwd: str = ""


@dataclass
class Turn:
    id: str
    session_id: str
    seq: int
    actor: str
    kind: str
    content: str
    created_at: str
    visible_to_local: bool
    metadata: dict[str, Any] = field(default_factory=dict)
    # Handle of the agent whose conversation this turn belongs to. Empty means
    # a session-wide notice that no model sees.
    agent: str = ""


@dataclass
class Summary:
    id: str
    session_id: str
    content: str
    created_at: str


@dataclass
class Prompt:
    id: str
    session_id: str
    content: str
    created_at: str
    author: str = "local_llm"


@dataclass
class CommandRecord:
    id: str
    session_id: str
    turn_id: str | None
    proposed_at: str
    command: str
    cwd: str | None
    kind: str
    status: str
    decision: str | None = None
    decision_reason: str | None = None
    grok_review: str | None = None
    exit_code: int | None = None
    stdout: str | None = None
    stderr: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    timeout_s: int | None = None


@dataclass
class ProcessRecord:
    pid: int
    session_id: str
    command: str
    started_at: str
    stopped_at: str | None
    log_path: str


@dataclass
class HistoryItem:
    key: str
    kind: str  # question, answer, summary, prompt, grok
    actor: str
    created_at: str
    content: str
    source_id: str


@dataclass
class Instruction:
    op: str
    raw: str
    command: str | None = None
    path: str | None = None
    content: str | None = None
    cwd: str | None = None
    pid: int | None = None
    malformed: bool = False
    partial: bool = False
    ambiguous: bool = False
    error: str | None = None

    def shell_text(self) -> str:
        if self.op == "shell":
            return self.command or ""
        if self.op == "start_process":
            return self.command or ""
        if self.op == "stop_process":
            return f"stop pid {self.pid}" if self.pid is not None else "stop pid"
        if self.op == "read_file":
            return f"read {self.path or ''}"
        if self.op == "write_file":
            preview = (self.content or "").replace("\n", " ")
            if len(preview) > 80:
                preview = preview[:77] + "..."
            return f"write {self.path or ''} ({len(self.content or '')} chars) {preview}"
        return self.raw


@dataclass
class RelayBlock:
    text: str
    partial: bool = False


@dataclass
class SafetyAssessment:
    level: str  # ok, warn, block
    reasons: list[str]
    interactive: bool = False
    ambiguous: bool = False


@dataclass
class Step:
    """One delivery to one agent inside a job.

    When an agent's own loop of host commands has finished, its outcome goes
    to ``reply_chain[0]``, so a chain of hand-offs unwinds back to the person.
    """

    handle: str
    text: str | None
    kind: str = "message"  # message, route, results, return, delegate
    source: str = ""
    report: str = ""
    # Agents waiting for an outcome, nearest first. A route pushes its sender;
    # a return pops it.
    reply_chain: tuple[str, ...] = ()
    stored: bool = False
    final: bool = False
    commands_before: frozenset[str] | None = None


@dataclass
class Job:
    kind: str
    steps: list[Step] = field(default_factory=list)
    session_id: str | None = None
    on_done: Callable[[], None] | None = None
    store_notes: bool = True
    label: str = ""


@dataclass
class ApprovalRequest:
    op: str
    command: str
    cwd: str | None
    path: str | None
    file_content: str | None
    warnings: list[str]
    blocked: bool
    review_text: str | None
    review_error: str | None
    allow_review: bool
    reason: str


@dataclass
class ApprovalResult:
    decision: str  # approve, reject, review
    command: str | None = None
    path: str | None = None
    file_content: str | None = None
    cwd: str | None = None


@dataclass
class ForwardRequest:
    text: str
    partial: bool
    warnings: list[str]
    source: str = ""
    target: str = "local"
    kind: str = "route"  # route, results, return, or tool


@dataclass
class LLMReply:
    text: str
    refused: bool = False
    # Set when the chat was trimmed to fit the model's context.
    trimmed: str = ""
