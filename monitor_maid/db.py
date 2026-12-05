"""SQLite storage. All access stays on the GUI thread."""

from __future__ import annotations

import json
import re
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from monitor_maid.agents import BACKENDS, Agent, legacy_agent
from monitor_maid.models import (
    SESSION_ACTORS,
    CommandRecord,
    Prompt,
    ProcessRecord,
    Session,
    Summary,
    Turn,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT,
    status TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    auto_limit INTEGER NOT NULL DEFAULT 4,
    auto_used INTEGER NOT NULL DEFAULT 0,
    route_mode TEXT NOT NULL,
    route_limit INTEGER NOT NULL DEFAULT 4,
    route_used INTEGER NOT NULL DEFAULT 0,
    monitor_mode INTEGER NOT NULL DEFAULT 0,
    ollama_model TEXT,
    cwd TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    seq INTEGER NOT NULL,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    visible_to_local INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    agent TEXT NOT NULL DEFAULT '',
    UNIQUE(session_id, seq)
);

CREATE TABLE IF NOT EXISTS agents (
    session_id TEXT NOT NULL REFERENCES sessions(id),
    handle TEXT NOT NULL,
    backend TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT '',
    pending_id TEXT NOT NULL DEFAULT '',
    always_approve INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY(session_id, handle)
);

CREATE TABLE IF NOT EXISTS summaries (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prompts (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT 'local_llm'
);

CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    turn_id TEXT,
    proposed_at TEXT NOT NULL,
    command TEXT NOT NULL,
    cwd TEXT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    decision TEXT,
    decision_reason TEXT,
    grok_review TEXT,
    exit_code INTEGER,
    stdout TEXT,
    stderr TEXT,
    started_at TEXT,
    finished_at TEXT,
    timeout_s INTEGER
);

CREATE TABLE IF NOT EXISTS processes (
    pid INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    command TEXT NOT NULL,
    started_at TEXT NOT NULL,
    stopped_at TEXT,
    log_path TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_commands_session ON commands(session_id, proposed_at);
CREATE INDEX IF NOT EXISTS idx_summaries_session ON summaries(session_id);
CREATE INDEX IF NOT EXISTS idx_prompts_session ON prompts(session_id);
"""

_SESSION_FIELDS = {
    "title",
    "status",
    "closed_at",
    "execution_mode",
    "auto_limit",
    "auto_used",
    "route_mode",
    "route_limit",
    "route_used",
    "monitor_mode",
    "ollama_model",
    "cwd",
    "updated_at",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return str(uuid.uuid4())


# "Claude · opus session: <id>", "Grok Build session: <id>", or
# "Claude session (@claude2): <id>" as written when a model session ends.
_SESSION_NOTE = re.compile(
    r"^(Claude[^:\n]*?|Grok Build|Grok[^:\n]*?) session(?: \(@([a-z][a-z0-9_-]*)\))?: "
    r"([0-9a-fA-F-]{8,})$"
)


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        self._conn.close()

    def migrate(self) -> None:
        self._rename_conclusions_to_prompts()
        self._rename_relay_columns()
        self._conn.executescript(SCHEMA)
        self._ensure_session_cwd()
        self._ensure_turn_agents()
        self._ensure_session_agents()
        self._finish_prompt_migration()
        self._backfill_agents()
        self.set_setting("schema_version", "2")
        self._conn.commit()

    def _columns(self, table: str) -> set[str]:
        return {
            str(row["name"])
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }

    def _rename_relay_columns(self) -> None:
        """Grok-only forward settings became the route budget for every agent."""
        if "sessions" not in self._table_names():
            return
        columns = self._columns("sessions")
        for old, new in (
            ("grok_relay_mode", "route_mode"),
            ("grok_relay_limit", "route_limit"),
            ("grok_relay_used", "route_used"),
        ):
            if old in columns and new not in columns:
                self._conn.execute(f"ALTER TABLE sessions RENAME COLUMN {old} TO {new}")

    def _ensure_turn_agents(self) -> None:
        """Give every stored turn the handle of the conversation it belongs to."""
        if "agent" not in self._columns("turns"):
            self._conn.execute("ALTER TABLE turns ADD COLUMN agent TEXT NOT NULL DEFAULT ''")
            rows = self._conn.execute(
                "SELECT id, actor, visible_to_local, metadata_json FROM turns"
            ).fetchall()
            for row in rows:
                try:
                    metadata = json.loads(row["metadata_json"] or "{}")
                except json.JSONDecodeError:
                    metadata = {}
                handle = legacy_agent(
                    str(row["actor"]),
                    bool(row["visible_to_local"]),
                    metadata if isinstance(metadata, dict) else {},
                )
                if handle:
                    self._conn.execute(
                        "UPDATE turns SET agent = ? WHERE id = ?", (handle, row["id"])
                    )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_turns_agent ON turns(session_id, agent, seq)"
        )

    def _ensure_session_agents(self) -> None:
        """Every session has the local agent its turns were written for."""
        rows = self._conn.execute(
            "SELECT id, ollama_model, created_at FROM sessions "
            "WHERE id NOT IN (SELECT session_id FROM agents WHERE handle = 'local')"
        ).fetchall()
        for row in rows:
            self._conn.execute(
                "INSERT INTO agents (session_id, handle, backend, model, created_at) "
                "VALUES (?, 'local', 'ollama', ?, ?)",
                (row["id"], row["ollama_model"] or "", row["created_at"]),
            )
        for backend in ("grok", "claude"):
            rows = self._conn.execute(
                "SELECT DISTINCT session_id FROM turns WHERE agent = ? "
                "AND session_id NOT IN (SELECT session_id FROM agents WHERE handle = ?)",
                (backend, backend),
            ).fetchall()
            for row in rows:
                self._conn.execute(
                    "INSERT INTO agents (session_id, handle, backend, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (row["session_id"], backend, backend, utc_now()),
                )

    def _backfill_agents(self) -> None:
        """Fill in the model and CLI session of agents made from older sessions.

        The migration that made agents did not know which Claude or Grok model
        a session used, or which CLI session to resume. The turns do: each
        message records its model, and ending a model session wrote a note
        such as "Claude · opus session: <id>". Runs once, so a session the
        person ends later is not brought back.
        """
        if self.get_setting("agents_backfilled", "") == "1":
            return
        rows = self._conn.execute(
            "SELECT session_id, handle, backend, model, external_id, pending_id FROM agents "
            "WHERE backend IN ('grok', 'claude')"
        ).fetchall()
        for row in rows:
            sid, handle, backend = row["session_id"], row["handle"], row["backend"]
            model = row["model"]
            if not model:
                model = self._last_model(sid, handle)
            external = row["external_id"]
            if not external and not row["pending_id"]:
                external = self._noted_session(sid, handle, backend)
            if model != row["model"] or external != row["external_id"]:
                self._conn.execute(
                    "UPDATE agents SET model = ?, external_id = ? "
                    "WHERE session_id = ? AND handle = ?",
                    (model, external, sid, handle),
                )
        self.set_setting("agents_backfilled", "1")

    def _last_model(self, session_id: str, handle: str) -> str:
        rows = self._conn.execute(
            "SELECT metadata_json FROM turns WHERE session_id = ? AND agent = ? "
            "AND actor = 'user' ORDER BY seq DESC",
            (session_id, handle),
        ).fetchall()
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except json.JSONDecodeError:
                continue
            model = metadata.get("model") if isinstance(metadata, dict) else None
            if isinstance(model, str) and model.strip():
                return model.strip()
        return ""

    def _noted_session(self, session_id: str, handle: str, backend: str) -> str:
        """The newest "… session: <id>" note for this agent, if only it could have written it."""
        same_backend = self._conn.execute(
            "SELECT COUNT(*) FROM agents WHERE session_id = ? AND backend = ?",
            (session_id, backend),
        ).fetchone()[0]
        rows = self._conn.execute(
            "SELECT content FROM turns WHERE session_id = ? AND actor = 'system' "
            "ORDER BY seq DESC",
            (session_id,),
        ).fetchall()
        for row in rows:
            match = _SESSION_NOTE.match((row["content"] or "").strip())
            if not match:
                continue
            label, noted_handle, external = match.groups()
            noted_backend = "claude" if label.startswith("Claude") else "grok"
            if noted_backend != backend:
                continue
            if noted_handle:
                if noted_handle == handle:
                    return external
                continue
            if same_backend == 1:
                return external
        return ""

    def _table_names(self) -> set[str]:
        rows = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        return {str(row["name"]) for row in rows}

    def _rename_conclusions_to_prompts(self) -> None:
        names = self._table_names()
        if "conclusions" in names and "prompts" not in names:
            self._conn.execute("ALTER TABLE conclusions RENAME TO prompts")

    def _ensure_session_cwd(self) -> None:
        if "sessions" not in self._table_names():
            return
        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "cwd" not in columns:
            self._conn.execute(
                "ALTER TABLE sessions ADD COLUMN cwd TEXT NOT NULL DEFAULT ''"
            )

    def _finish_prompt_migration(self) -> None:
        names = self._table_names()
        if "conclusions" in names and "prompts" in names:
            columns = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(conclusions)").fetchall()
            }
            if "author" in columns:
                self._conn.execute(
                    "INSERT OR IGNORE INTO prompts "
                    "(id, session_id, content, created_at, author) "
                    "SELECT id, session_id, content, created_at, author FROM conclusions"
                )
            else:
                self._conn.execute(
                    "INSERT OR IGNORE INTO prompts "
                    "(id, session_id, content, created_at, author) "
                    "SELECT id, session_id, content, created_at, 'local_llm' FROM conclusions"
                )
            self._conn.execute("DROP TABLE conclusions")
        if "prompts" in self._table_names():
            columns = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(prompts)").fetchall()
            }
            if "author" not in columns:
                self._conn.execute(
                    "ALTER TABLE prompts ADD COLUMN author TEXT NOT NULL DEFAULT 'local_llm'"
                )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_prompts_session ON prompts(session_id)"
            )
        self._conn.execute("UPDATE turns SET kind = 'prompt' WHERE kind = 'conclusion'")
        self._conn.execute("DROP INDEX IF EXISTS idx_conclusions_session")

    def get_setting(self, key: str, default: str = "") -> str:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        return str(row["value"])

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self._conn.commit()

    def crash_marker(self) -> tuple[bool, str | None]:
        running = self.get_setting("app_running", "0") == "1"
        last = self.get_setting("last_session_id", "") or None
        return running, last

    def set_running(self, running: bool, session_id: str | None = None) -> None:
        self.set_setting("app_running", "1" if running else "0")
        if session_id is not None:
            self.set_setting("last_session_id", session_id)

    def set_last_session(self, session_id: str) -> None:
        self.set_setting("last_session_id", session_id)

    def create_session(
        self,
        *,
        title: str,
        execution_mode: str,
        auto_limit: int,
        route_mode: str,
        route_limit: int,
        monitor_mode: bool,
        ollama_model: str | None,
        cwd: str = "",
    ) -> Session:
        now = utc_now()
        session_id = _new_id()
        self._conn.execute(
            """
            INSERT INTO sessions (
                id, title, created_at, updated_at, closed_at, status,
                execution_mode, auto_limit, auto_used,
                route_mode, route_limit, route_used,
                monitor_mode, ollama_model, cwd
            ) VALUES (?, ?, ?, ?, NULL, 'open', ?, ?, 0, ?, ?, 0, ?, ?, ?)
            """,
            (
                session_id,
                title,
                now,
                now,
                execution_mode,
                auto_limit,
                route_mode,
                route_limit,
                1 if monitor_mode else 0,
                ollama_model,
                cwd,
            ),
        )
        self._conn.execute(
            "INSERT INTO agents (session_id, handle, backend, model, created_at) "
            "VALUES (?, 'local', 'ollama', ?, ?)",
            (session_id, ollama_model or "", now),
        )
        self._conn.commit()
        session = self.get_session(session_id)
        assert session is not None
        return session

    def get_session(self, session_id: str) -> Session | None:
        row = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return _session(row) if row else None

    def list_sessions(self) -> list[Session]:
        rows = self._conn.execute(
            "SELECT * FROM sessions ORDER BY updated_at DESC"
        ).fetchall()
        return [_session(row) for row in rows]

    def update_session(self, session_id: str, **fields: Any) -> Session:
        unknown = set(fields) - _SESSION_FIELDS
        if unknown:
            raise ValueError(f"Unknown session fields: {sorted(unknown)}")
        if "updated_at" not in fields:
            fields["updated_at"] = utc_now()
        if "monitor_mode" in fields:
            fields["monitor_mode"] = 1 if fields["monitor_mode"] else 0
        assignments = ", ".join(f"{column} = ?" for column in fields)
        values = list(fields.values()) + [session_id]
        self._conn.execute(f"UPDATE sessions SET {assignments} WHERE id = ?", values)
        self._conn.commit()
        session = self.get_session(session_id)
        if session is None:
            raise KeyError(session_id)
        return session

    def delete_session_if_empty(self, session_id: str) -> bool:
        turns = self._conn.execute(
            "SELECT COUNT(*) AS n FROM turns WHERE session_id = ?", (session_id,)
        ).fetchone()["n"]
        if turns:
            return False
        self._conn.execute("DELETE FROM agents WHERE session_id = ?", (session_id,))
        self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        self._conn.commit()
        return True

    def delete_session(self, session_id: str) -> bool:
        """Remove a session and the transcript, notes, and command rows stored on it."""
        if self.get_session(session_id) is None:
            return False
        logs = [
            row["log_path"]
            for row in self._conn.execute(
                "SELECT log_path FROM processes WHERE session_id = ?",
                (session_id,),
            ).fetchall()
        ]
        try:
            for table in ("commands", "turns", "summaries", "prompts", "processes", "agents"):
                self._conn.execute(
                    f"DELETE FROM {table} WHERE session_id = ?",
                    (session_id,),
                )
            deleted = self._conn.execute(
                "DELETE FROM sessions WHERE id = ?",
                (session_id,),
            ).rowcount
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        if not deleted:
            return False
        for path in logs:
            try:
                file = Path(path)
                if file.is_file():
                    file.unlink()
            except OSError:
                pass
        if self.get_setting("last_session_id", "") == session_id:
            self.set_setting("last_session_id", "")
        return True

    def mark_closed(self, session_id: str) -> Session:
        return self.update_session(session_id, status="closed", closed_at=utc_now())

    def reopen_session(self, session_id: str) -> Session:
        return self.update_session(session_id, status="open", closed_at=None)

    def add_turn(
        self,
        session_id: str,
        *,
        actor: str,
        kind: str,
        content: str,
        visible_to_local: bool = True,
        metadata: dict | None = None,
        agent: str | None = None,
    ) -> Turn:
        """Store one turn under the conversation of ``agent``.

        Without ``agent`` the old rule applies: visible turns belong to the
        local agent, and Grok or Claude turns to those agents. A session
        agent's reply never enters a stateless model's context.
        """
        if agent is None:
            if actor in SESSION_ACTORS:
                visible_to_local = False
            agent = legacy_agent(actor, visible_to_local, metadata)
        else:
            row = self._conn.execute(
                "SELECT backend FROM agents WHERE session_id = ? AND handle = ?",
                (session_id, agent),
            ).fetchone()
            stateless = (row is None and agent == "local") or (
                row is not None and BACKENDS.get(str(row["backend"])) is not None
                and BACKENDS[str(row["backend"])].stateless
            )
            visible_to_local = bool(agent) and stateless
        now = utc_now()
        seq_row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS seq FROM turns WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        turn_id = _new_id()
        self._conn.execute(
            """
            INSERT INTO turns (
                id, session_id, seq, actor, kind, content, created_at,
                visible_to_local, metadata_json, agent
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                turn_id,
                session_id,
                int(seq_row["seq"]),
                actor,
                kind,
                content,
                now,
                1 if visible_to_local else 0,
                json.dumps(metadata or {}),
                agent,
            ),
        )
        title = self._maybe_title(session_id, actor, kind, content, metadata)
        if title:
            self._conn.execute(
                "UPDATE sessions SET updated_at = ?, title = ? WHERE id = ?",
                (now, title, session_id),
            )
        else:
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, session_id),
            )
        self._conn.commit()
        turn = self._get_turn(turn_id)
        assert turn is not None
        return turn

    def list_turns(self, session_id: str) -> list[Turn]:
        rows = self._conn.execute(
            "SELECT * FROM turns WHERE session_id = ? ORDER BY seq ASC",
            (session_id,),
        ).fetchall()
        return [_turn(row) for row in rows]

    def get_turn(self, turn_id: str) -> Turn | None:
        return self._get_turn(turn_id)

    def add_summary(self, session_id: str, content: str) -> Summary:
        now = utc_now()
        summary_id = _new_id()
        self._conn.execute(
            "INSERT INTO summaries (id, session_id, content, created_at) VALUES (?, ?, ?, ?)",
            (summary_id, session_id, content, now),
        )
        self._conn.commit()
        return Summary(id=summary_id, session_id=session_id, content=content, created_at=now)

    def add_prompt(self, session_id: str, content: str, author: str = "local_llm") -> Prompt:
        now = utc_now()
        prompt_id = _new_id()
        stored_author = author if author == "local_llm" or author in SESSION_ACTORS else "local_llm"
        self._conn.execute(
            "INSERT INTO prompts (id, session_id, content, created_at, author) "
            "VALUES (?, ?, ?, ?, ?)",
            (prompt_id, session_id, content, now, stored_author),
        )
        self._conn.commit()
        return Prompt(
            id=prompt_id,
            session_id=session_id,
            content=content,
            created_at=now,
            author=stored_author,
        )

    def get_summary(self, summary_id: str) -> Summary | None:
        row = self._conn.execute(
            "SELECT * FROM summaries WHERE id = ?", (summary_id,)
        ).fetchone()
        if row is None:
            return None
        return Summary(
            id=row["id"],
            session_id=row["session_id"],
            content=row["content"],
            created_at=row["created_at"],
        )

    def list_summaries(self, session_id: str) -> list[Summary]:
        rows = self._conn.execute(
            "SELECT * FROM summaries WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ).fetchall()
        return [
            Summary(
                id=row["id"],
                session_id=row["session_id"],
                content=row["content"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def get_prompt(self, prompt_id: str) -> Prompt | None:
        row = self._conn.execute(
            "SELECT * FROM prompts WHERE id = ?", (prompt_id,)
        ).fetchone()
        if row is None:
            return None
        return _prompt(row)

    def list_prompts(self, session_id: str) -> list[Prompt]:
        rows = self._conn.execute(
            "SELECT * FROM prompts WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ).fetchall()
        return [_prompt(row) for row in rows]

    def add_command(self, record: CommandRecord) -> CommandRecord:
        self._conn.execute(
            """
            INSERT INTO commands (
                id, session_id, turn_id, proposed_at, command, cwd, kind, status,
                decision, decision_reason, grok_review, exit_code, stdout, stderr,
                started_at, finished_at, timeout_s
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.id,
                record.session_id,
                record.turn_id,
                record.proposed_at,
                record.command,
                record.cwd,
                record.kind,
                record.status,
                record.decision,
                record.decision_reason,
                record.grok_review,
                record.exit_code,
                record.stdout,
                record.stderr,
                record.started_at,
                record.finished_at,
                record.timeout_s,
            ),
        )
        self._conn.commit()
        return record

    def update_command(self, command_id: str, **fields: Any) -> None:
        allowed = {
            "status",
            "decision",
            "decision_reason",
            "grok_review",
            "exit_code",
            "stdout",
            "stderr",
            "started_at",
            "finished_at",
            "timeout_s",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown command fields: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{column} = ?" for column in fields)
        values = list(fields.values()) + [command_id]
        self._conn.execute(f"UPDATE commands SET {assignments} WHERE id = ?", values)
        self._conn.commit()

    def list_commands(self, session_id: str) -> list[CommandRecord]:
        rows = self._conn.execute(
            "SELECT * FROM commands WHERE session_id = ? ORDER BY proposed_at ASC",
            (session_id,),
        ).fetchall()
        return [_command(row) for row in rows]

    def add_process(self, pid: int, session_id: str, command: str, log_path: str) -> None:
        self._conn.execute(
            """
            INSERT INTO processes (pid, session_id, command, started_at, stopped_at, log_path)
            VALUES (?, ?, ?, ?, NULL, ?)
            ON CONFLICT(pid) DO UPDATE SET
                session_id = excluded.session_id,
                command = excluded.command,
                started_at = excluded.started_at,
                stopped_at = NULL,
                log_path = excluded.log_path
            """,
            (pid, session_id, command, utc_now(), log_path),
        )
        self._conn.commit()

    def mark_process_stopped(self, pid: int) -> None:
        self._conn.execute(
            "UPDATE processes SET stopped_at = ? WHERE pid = ?",
            (utc_now(), pid),
        )
        self._conn.commit()

    def list_processes(self, session_id: str | None = None, *, running_only: bool = False) -> list[ProcessRecord]:
        sql = "SELECT * FROM processes"
        clauses: list[str] = []
        values: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            values.append(session_id)
        if running_only:
            clauses.append("stopped_at IS NULL")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY started_at ASC"
        rows = self._conn.execute(sql, values).fetchall()
        return [
            ProcessRecord(
                pid=int(row["pid"]),
                session_id=row["session_id"],
                command=row["command"],
                started_at=row["started_at"],
                stopped_at=row["stopped_at"],
                log_path=row["log_path"],
            )
            for row in rows
        ]

    def allowed_pids(self) -> dict[int, str]:
        return {
            record.pid: record.command
            for record in self.list_processes(running_only=True)
        }

    # --- agents ------------------------------------------------------------

    def list_agents(self, session_id: str) -> list[Agent]:
        rows = self._conn.execute(
            "SELECT * FROM agents WHERE session_id = ? ORDER BY created_at ASC, rowid ASC",
            (session_id,),
        ).fetchall()
        return [_agent(row) for row in rows]

    def get_agent(self, session_id: str, handle: str) -> Agent | None:
        row = self._conn.execute(
            "SELECT * FROM agents WHERE session_id = ? AND handle = ?",
            (session_id, handle),
        ).fetchone()
        return _agent(row) if row else None

    def save_agent(self, agent: Agent) -> Agent:
        """Insert or replace one agent. The handle is its identity in the session."""
        if agent.backend not in BACKENDS:
            raise ValueError(f"Unknown backend: {agent.backend}")
        existing = self.get_agent(agent.session_id, agent.handle)
        created = existing.created_at if existing else (agent.created_at or utc_now())
        self._conn.execute(
            """
            INSERT INTO agents (
                session_id, handle, backend, model, external_id, pending_id,
                always_approve, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, handle) DO UPDATE SET
                backend = excluded.backend,
                model = excluded.model,
                external_id = excluded.external_id,
                pending_id = excluded.pending_id,
                always_approve = excluded.always_approve
            """,
            (
                agent.session_id,
                agent.handle,
                agent.backend,
                agent.model,
                agent.external_id,
                agent.pending_id,
                1 if agent.always_approve else 0,
                created,
            ),
        )
        self._conn.commit()
        saved = self.get_agent(agent.session_id, agent.handle)
        assert saved is not None
        return saved

    def _maybe_title(
        self,
        session_id: str,
        actor: str,
        kind: str,
        content: str,
        metadata: dict | None,
    ) -> str | None:
        # The person's own first message names the session, whichever agent it went to.
        if actor != "user" or kind != "message" or (metadata or {}).get("from"):
            return None
        if (metadata or {}).get("interact") or (metadata or {}).get("delegate"):
            return None
        session = self.get_session(session_id)
        if session is None or session.title != "New session":
            return None
        compact = " ".join(content.split())
        if not compact:
            return None
        if len(compact) > 60:
            compact = compact[:57] + "..."
        return compact

    def _get_turn(self, turn_id: str) -> Turn | None:
        row = self._conn.execute("SELECT * FROM turns WHERE id = ?", (turn_id,)).fetchone()
        return _turn(row) if row else None


def _session(row: sqlite3.Row) -> Session:
    return Session(
        id=row["id"],
        title=row["title"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        closed_at=row["closed_at"],
        status=row["status"],
        execution_mode=row["execution_mode"],
        auto_limit=int(row["auto_limit"]),
        auto_used=int(row["auto_used"]),
        route_mode=row["route_mode"],
        route_limit=int(row["route_limit"]),
        route_used=int(row["route_used"]),
        monitor_mode=bool(row["monitor_mode"]),
        ollama_model=row["ollama_model"],
        cwd=str(row["cwd"] or "") if "cwd" in row.keys() else "",
    )


def _turn(row: sqlite3.Row) -> Turn:
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except json.JSONDecodeError:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    return Turn(
        id=row["id"],
        session_id=row["session_id"],
        seq=int(row["seq"]),
        actor=row["actor"],
        kind=row["kind"],
        content=row["content"],
        created_at=row["created_at"],
        visible_to_local=bool(row["visible_to_local"]),
        metadata=metadata,
        agent=str(row["agent"] or "") if "agent" in row.keys() else "",
    )


def _prompt(row: sqlite3.Row) -> Prompt:
    author = "local_llm"
    if "author" in row.keys() and (row["author"] == "local_llm" or row["author"] in SESSION_ACTORS):
        author = str(row["author"])
    return Prompt(
        id=row["id"],
        session_id=row["session_id"],
        content=row["content"],
        created_at=row["created_at"],
        author=author,
    )


def _command(row: sqlite3.Row) -> CommandRecord:
    return CommandRecord(
        id=row["id"],
        session_id=row["session_id"],
        turn_id=row["turn_id"],
        proposed_at=row["proposed_at"],
        command=row["command"],
        cwd=row["cwd"],
        kind=row["kind"],
        status=row["status"],
        decision=row["decision"],
        decision_reason=row["decision_reason"],
        grok_review=row["grok_review"],
        exit_code=row["exit_code"],
        stdout=row["stdout"],
        stderr=row["stderr"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        timeout_s=row["timeout_s"],
    )


def _agent(row: sqlite3.Row) -> Agent:
    return Agent(
        session_id=row["session_id"],
        handle=row["handle"],
        backend=row["backend"],
        model=row["model"] or "",
        external_id=row["external_id"] or "",
        pending_id=row["pending_id"] or "",
        always_approve=bool(row["always_approve"]),
        created_at=row["created_at"],
    )
