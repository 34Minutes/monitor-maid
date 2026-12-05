"""Headless Claude Code sessions through the `claude` command.

Monitor Maid does not open the Claude TUI. Every Claude turn is one process:

    claude -p "<prompt>" --output-format stream-json --verbose [session flags]

The process working directory is the wrapper session's folder. stdin is closed
for a short prompt so a missing flag cannot fall through into the interactive
UI. A very long prompt is written to stdin with `-p` still set, which keeps
the TUI closed. stream-json events carry `session_id` for the next `--resume`.

`MONITOR_MAID_CLAUDE` overrides the binary used for tests. The app otherwise
looks up `claude` on the login-shell PATH, the same one host commands use.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from monitor_maid.executor import command_environment
from monitor_maid.registry import CLAUDE_MODELS

_PROMPT_ARG_LIMIT = 80_000

_RESERVED_FLAGS = frozenset(
    {
        "-p",
        "--print",
        "--resume",
        "-r",
        "--session-id",
        "--model",
        "--output-format",
        "--verbose",
        "--permission-mode",
        "--permission-prompts",
        "--dangerously-skip-permissions",
    }
)

_AUTH_MARKERS = (
    "not logged in",
    "not signed in",
    "login required",
    "please run /login",
    "authentication",
    "unauthorized",
    "invalid api key",
    "oauth",
)

_UUID = re.compile(
    r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"
)


class ClaudeBuildError(Exception):
    """A claude command that did not produce a usable reply."""

    def __init__(
        self,
        message: str,
        kind: str = "exit",
        *,
        session_id: str | None = None,
        text: str = "",
        stderr: str = "",
        exit_code: int | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        self.session_id = session_id
        self.text = text
        self.stderr = stderr
        self.exit_code = exit_code


@dataclass
class ListedSession:
    """One Claude Code session stored for a working directory."""

    session_id: str
    created: str
    updated: str
    status: str
    summary: str


@dataclass
class ClaudeBuildConfig:
    """Last directory and session. Stored as JSON beside the database."""

    cwd: str = ""
    session_id: str = ""
    bound: bool = False
    pending_session_id: str = ""
    model: str = ""
    always_approve: bool = False

    def to_dict(self) -> dict:
        return {
            "cwd": self.cwd,
            "session_id": self.session_id,
            "bound": self.bound,
            "pending_session_id": self.pending_session_id,
            "model": self.model,
            "always_approve": self.always_approve,
        }

    @classmethod
    def from_dict(cls, raw: object) -> ClaudeBuildConfig:
        data = raw if isinstance(raw, dict) else {}
        return cls(
            cwd=str(data.get("cwd") or ""),
            session_id=str(data.get("session_id") or ""),
            bound=bool(data.get("bound")),
            pending_session_id=str(data.get("pending_session_id") or ""),
            model=str(data.get("model") or ""),
            always_approve=bool(data.get("always_approve")),
        )


@dataclass
class RunSpec:
    """One headless prompt."""

    cwd: str
    prompt: str
    resume_id: str | None = None
    new_session_id: str | None = None
    model: str | None = None
    always_approve: bool = False
    extra_args: list[str] = field(default_factory=list)
    # Added to the environment of the claude process.
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class StreamEvent:
    source: str
    kind: str
    text: str = ""
    session_id: str | None = None


@dataclass
class RunResult:
    exit_code: int
    session_id: str | None
    text: str
    display: str
    stderr: str
    refused: bool = False


def config_path(db_path: Path) -> Path:
    """JSON file next to the SQLite database, so a test database stays isolated."""
    return Path(db_path).parent / "claude-build.json"


def load_config(path: Path) -> ClaudeBuildConfig:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ClaudeBuildConfig()
    return ClaudeBuildConfig.from_dict(raw)


def save_config(config: ClaudeBuildConfig, path: Path) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(config.to_dict(), indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass


def _search_path() -> str:
    return command_environment().get("PATH") or os.defpath


def claude_available() -> bool:
    """True when a claude binary can be resolved. Does not start it."""
    override = os.environ.get("MONITOR_MAID_CLAUDE", "").strip()
    if override:
        return Path(override).is_file()
    return shutil.which("claude", path=_search_path()) is not None


def resolve_binary(binary: str | None = None) -> str:
    if binary:
        return binary
    override = os.environ.get("MONITOR_MAID_CLAUDE", "").strip()
    if override:
        if not Path(override).is_file():
            raise ClaudeBuildError(
                f"MONITOR_MAID_CLAUDE does not point at a file: {override}",
                "not_found",
            )
        return override
    found = shutil.which("claude", path=_search_path())
    if not found:
        raise ClaudeBuildError(
            "claude was not found on PATH. Install Claude Code, then start "
            "Monitor Maid again.",
            "not_found",
        )
    return found


def validate_directory(cwd: str) -> Path:
    text = (cwd or "").strip()
    if not text:
        raise ClaudeBuildError("Choose a directory for the Claude session.", "bad_args")
    path = Path(text).expanduser()
    if not path.is_dir():
        raise ClaudeBuildError(f"Directory does not exist: {path}", "bad_args")
    return path.resolve()


def list_models() -> list[str]:
    """Aliases registered for the Claude Code `--model` flag."""
    return list(CLAUDE_MODELS)


def project_dir(cwd: str, *, root: Path | None = None) -> Path:
    """Folder where Claude Code stores sessions for `cwd`.

    Claude replaces every character that is not a letter or digit with `-`.
    `root` overrides `~/.claude/projects` in tests.
    """
    directory = validate_directory(cwd)
    token = re.sub(r"[^A-Za-z0-9]", "-", str(directory))
    base = root if root is not None else Path.home() / ".claude" / "projects"
    return Path(base) / token


def build_command(spec: RunSpec, binary: str, *, prompt_on_stdin: bool = False) -> list[str]:
    """Argv for one headless run. The prompt is an argument, never a shell string."""
    if spec.resume_id and spec.new_session_id:
        raise ClaudeBuildError(
            "Use --resume for an existing session, or --session-id for a new one.",
            "bad_args",
        )
    command = [binary, "-p"]
    if not prompt_on_stdin:
        command.append(spec.prompt)
    command.extend(
        [
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-prompts",
            "none",
        ]
    )
    if spec.always_approve:
        command.append("--dangerously-skip-permissions")
    else:
        command.extend(["--permission-mode", "acceptEdits"])
    if spec.resume_id:
        command.extend(["--resume", spec.resume_id])
    elif spec.new_session_id:
        command.extend(["--session-id", spec.new_session_id])
    if spec.model:
        command.extend(["--model", spec.model])
    for part in spec.extra_args:
        if part in _RESERVED_FLAGS:
            raise ClaudeBuildError(
                f"{part} is already set by Monitor Maid.",
                "bad_args",
            )
    command.extend(spec.extra_args)
    return command


def parse_stdout_line(line: str) -> StreamEvent | None:
    """Turn one stream-json stdout line into an event."""
    raw = line.rstrip("\n")
    if not raw.strip():
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return StreamEvent(source="stdout", kind="text", text=raw + "\n")
    if not isinstance(payload, dict):
        return StreamEvent(source="stdout", kind="text", text=raw + "\n")
    kind = str(payload.get("type") or "")
    session_id = _session_field(payload)
    if kind == "assistant":
        text, tools = _assistant_parts(payload.get("message"))
        event_text = text
        if tools:
            note = "\n".join(f"tool: {name} started" for name in tools)
            event_text = f"{text}{note}" if not text else text
            if text:
                return StreamEvent(
                    source="stdout",
                    kind="text",
                    text=text,
                    session_id=session_id,
                )
            return StreamEvent(
                source="stdout",
                kind="tool_call",
                text=note,
                session_id=session_id,
            )
        if event_text:
            return StreamEvent(
                source="stdout",
                kind="text",
                text=event_text,
                session_id=session_id,
            )
        if session_id:
            return StreamEvent(source="stdout", kind="assistant", session_id=session_id)
        return None
    if kind == "result":
        if payload.get("is_error"):
            detail = str(payload.get("result") or payload.get("error") or "Claude reported an error.")
            return StreamEvent(
                source="stdout",
                kind="error",
                text=detail,
                session_id=session_id,
            )
        result = payload.get("result")
        text = result if isinstance(result, str) else ""
        return StreamEvent(
            source="stdout",
            kind="result",
            text=text,
            session_id=session_id,
        )
    if kind == "system":
        return StreamEvent(source="stdout", kind="system", session_id=session_id)
    if session_id:
        return StreamEvent(source="stdout", kind=kind or "raw", session_id=session_id)
    return None


def format_events(events: list[StreamEvent]) -> tuple[str, str]:
    """Chat text and the assistant text.

    Assistant `text` chunks are the reply. The final `result` string is used
    only when no assistant text arrived. Tool lines and stderr sit underneath.
    """
    chunks: list[str] = []
    result = ""
    notes: list[str] = []
    errors: list[str] = []
    stderr: list[str] = []
    for event in events:
        if event.kind == "text" and event.text:
            chunks.append(event.text)
        elif event.kind == "result" and event.text:
            result = event.text
        elif event.kind == "tool_call" and event.text:
            notes.append(event.text)
        elif event.kind == "error" and event.text:
            errors.append(event.text)
        elif event.kind == "stderr" and event.text.strip():
            stderr.append(event.text.rstrip())
    answer = "".join(chunks).strip() or result.strip()
    parts: list[str] = []
    if answer:
        parts.append(answer)
    if notes:
        parts.append("\n".join(notes))
    if errors:
        parts.append("error:\n" + "\n".join(errors))
    if stderr:
        parts.append("stderr:\n" + "\n".join(stderr))
    return "\n\n".join(parts).strip(), answer


def list_sessions(
    cwd: str,
    *,
    root: Path | None = None,
    limit: int = 20,
) -> list[ListedSession]:
    """Read Claude Code's on-disk sessions for `cwd`. No claude process is started."""
    directory = project_dir(cwd, root=root)
    if not directory.is_dir():
        return []
    found = _sessions_from_index(directory)
    if not found:
        found = _sessions_from_files(directory)
    else:
        found = [
            item
            for item in found
            if (directory / f"{item.session_id}.jsonl").is_file()
        ]
    return found[: max(1, limit)]


def export_session(session_id: str, output: Path, *, cwd: str, root: Path | None = None) -> Path:
    """Write the stored session as Markdown. The file must not already exist."""
    session = (session_id or "").strip()
    if not session:
        raise ClaudeBuildError("There is no Claude session to export.", "bad_args")
    target = Path(output)
    if target.exists():
        raise ClaudeBuildError("That export file already exists. Choose a new name.", "bad_args")
    source = project_dir(cwd, root=root) / f"{session}.jsonl"
    if not source.is_file():
        raise ClaudeBuildError(f"Claude session was not found: {session}", "not_found")
    target.write_text(_jsonl_to_markdown(source), encoding="utf-8")
    return target


def delete_session(session_id: str, *, cwd: str, root: Path | None = None) -> None:
    """Remove the stored jsonl for one session. The wrapper history is left as it is."""
    session = (session_id or "").strip()
    if not session:
        raise ClaudeBuildError("There is no Claude session to delete.", "bad_args")
    directory = project_dir(cwd, root=root)
    source = directory / f"{session}.jsonl"
    if not source.is_file():
        raise ClaudeBuildError(f"Claude session was not found: {session}", "not_found")
    source.unlink()
    _drop_index_entry(directory, session)


def run_prompt(
    spec: RunSpec,
    on_update: Callable[[str], None] | None = None,
    *,
    binary: str | None = None,
) -> RunResult:
    """Run one prompt. `on_update` receives the chat text so far.

    `on_update` may be called from a reader thread. It must only hand the
    string to the GUI thread.
    """
    directory = validate_directory(spec.cwd)
    exe = resolve_binary(binary)
    prompt_on_stdin = len(spec.prompt) > _PROMPT_ARG_LIMIT
    command = build_command(spec, exe, prompt_on_stdin=prompt_on_stdin)
    try:
        process = subprocess.Popen(
            command,
            cwd=str(directory),
            env={**command_environment(), **spec.env},
            stdin=subprocess.PIPE if prompt_on_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError as exc:
        raise ClaudeBuildError(
            "claude was not found on PATH. Install Claude Code, then start "
            "Monitor Maid again.",
            "not_found",
        ) from exc
    except OSError as exc:
        raise ClaudeBuildError(f"Could not start claude: {exc}", "exit") from exc

    if prompt_on_stdin and process.stdin is not None:
        try:
            process.stdin.write(spec.prompt)
            process.stdin.close()
        except OSError as exc:
            process.kill()
            raise ClaudeBuildError(f"Could not send the prompt to claude: {exc}", "exit") from exc

    events: list[StreamEvent] = []
    lock = threading.Lock()

    def publish(event: StreamEvent) -> None:
        with lock:
            events.append(event)
            display, _answer = format_events(events)
        if on_update and display:
            on_update(display)

    assert process.stdout is not None
    assert process.stderr is not None
    stdout_thread = threading.Thread(
        target=_read_stdout,
        args=(process.stdout, publish),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_read_stderr,
        args=(process.stderr, publish),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()
    stdout_thread.join()
    stderr_thread.join()
    code = process.wait()
    with lock:
        snapshot = list(events)
    display, answer = format_events(snapshot)
    stderr = "\n".join(event.text.rstrip() for event in snapshot if event.kind == "stderr")
    session_id = _session_id_from(snapshot, spec)
    if code != 0:
        kind = "auth" if _looks_like_auth(display, stderr) else "exit"
        raise ClaudeBuildError(
            _failure_message(code, display, stderr, kind),
            kind,
            session_id=session_id,
            text=display,
            stderr=stderr,
            exit_code=code,
        )
    return RunResult(
        exit_code=code,
        session_id=session_id,
        text=answer,
        display=display or answer,
        stderr=stderr,
        refused=False,
    )


def _assistant_parts(message: object) -> tuple[str, list[str]]:
    if not isinstance(message, dict):
        return "", []
    content = message.get("content")
    if isinstance(content, str):
        return content, []
    texts: list[str] = []
    tools: list[str] = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
            elif block.get("type") == "tool_use":
                tools.append(str(block.get("name") or "tool"))
    return "".join(texts), tools


def _session_field(payload: dict) -> str | None:
    for key in ("session_id", "sessionId"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _session_id_from(events: list[StreamEvent], spec: RunSpec) -> str | None:
    for event in reversed(events):
        if event.session_id:
            return event.session_id
    return spec.resume_id or spec.new_session_id


def _sessions_from_index(directory: Path) -> list[ListedSession]:
    path = directory / "sessions-index.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rows: list[object]
    if isinstance(raw, dict):
        rows = raw.get("entries") or raw.get("sessions") or []
    elif isinstance(raw, list):
        rows = raw
    else:
        return []
    if not isinstance(rows, list):
        return []
    found: list[ListedSession] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        session_id = str(row.get("sessionId") or row.get("session_id") or "").strip()
        if not _UUID.match(session_id):
            continue
        summary = str(row.get("summary") or row.get("firstPrompt") or "").strip()
        found.append(
            ListedSession(
                session_id=session_id,
                created=str(row.get("created") or row.get("createdAt") or ""),
                updated=str(row.get("modified") or row.get("updated") or ""),
                status="stored",
                summary=summary.replace("\n", " ")[:160],
            )
        )
    return found


def _sessions_from_files(directory: Path) -> list[ListedSession]:
    found: list[ListedSession] = []
    paths = [path for path in directory.glob("*.jsonl") if _UUID.match(path.stem)]
    paths.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    for path in paths:
        summary, created = _peek_jsonl(path)
        updated = datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="minutes")
        found.append(
            ListedSession(
                session_id=path.stem,
                created=created,
                updated=updated,
                status="stored",
                summary=summary,
            )
        )
    return found


def _peek_jsonl(path: Path) -> tuple[str, str]:
    summary = ""
    created = ""
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for _ in range(30):
                line = handle.readline()
                if not line:
                    break
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                if not created:
                    created = str(payload.get("timestamp") or payload.get("created") or "")
                if payload.get("type") == "summary":
                    summary = str(payload.get("summary") or "").strip()
                    if summary:
                        break
                if not summary:
                    text, _tools = _assistant_parts(payload.get("message"))
                    if not text and isinstance(payload.get("message"), dict):
                        content = payload["message"].get("content")
                        if isinstance(content, str):
                            text = content
                    if text.strip() and payload.get("type") in {None, "user", "assistant", ""}:
                        summary = text.strip()
    except OSError:
        return "", ""
    return summary.replace("\n", " ")[:160], created


def _jsonl_to_markdown(path: Path) -> str:
    parts: list[str] = [f"# Claude session {path.stem}", ""]
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            kind = str(payload.get("type") or "")
            message = payload.get("message")
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or kind or "note")
            text, tools = _assistant_parts(message)
            if isinstance(message.get("content"), str):
                text = str(message.get("content") or "")
            body = text.strip()
            if tools:
                body = (body + "\n\n" if body else "") + "\n".join(f"tool: {name}" for name in tools)
            if not body:
                continue
            parts.append(f"## {role}")
            parts.append("")
            parts.append(body)
            parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def _drop_index_entry(directory: Path, session_id: str) -> None:
    path = directory / "sessions-index.json"
    if not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    key = "entries" if isinstance(raw, dict) and "entries" in raw else "sessions"
    rows = raw.get(key) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return
    kept = [
        row
        for row in rows
        if not (
            isinstance(row, dict)
            and str(row.get("sessionId") or row.get("session_id") or "") == session_id
        )
    ]
    if isinstance(raw, dict):
        raw[key] = kept
        payload = raw
    else:
        payload = kept
    try:
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return


def _read_stdout(pipe, publish: Callable[[StreamEvent], None]) -> None:
    for line in pipe:
        event = parse_stdout_line(line)
        if event is not None:
            publish(event)
    pipe.close()


def _read_stderr(pipe, publish: Callable[[StreamEvent], None]) -> None:
    for line in pipe:
        text = line.rstrip("\n")
        if text.strip():
            publish(StreamEvent(source="stderr", kind="stderr", text=text))
    pipe.close()


def _failure_message(code: int, display: str, stderr: str, kind: str) -> str:
    if kind == "auth":
        return "Claude is not signed in. Run `claude` once and sign in, then try again."
    detail = stderr.strip() or display.strip() or f"exit {code}"
    first = detail.splitlines()[0]
    return f"Claude exited {code}: {first}"


def _looks_like_auth(*chunks: str) -> bool:
    blob = "\n".join(chunks).lower()
    return any(marker in blob for marker in _AUTH_MARKERS)
