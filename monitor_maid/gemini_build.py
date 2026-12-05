"""Headless Gemini CLI sessions through the `gemini` command.

Every Gemini turn is one process:

    gemini --skip-trust -p "<prompt>" --output-format stream-json [session flags]

Checked against Gemini CLI 0.72.0 on 2026-12-05:

- stream-json prints one JSON object per line: `init` (with `session_id`),
  `message` (`role`, `content`, `delta`), `tool_use`, `tool_result`, `error`
  and a final `result` (`status` "success" or "error", with `error.message`).
- Headless runs refuse an untrusted folder (exit 55) unless `--skip-trust` is
  given. That trusts the folder for this run only.
- Signing in with a personal Google account is refused ("no longer
  supported"). An API key works: GEMINI_API_KEY, from the login shell.
- `--resume <uuid>` continues a session, `--session-id <uuid>` starts one
  with a chosen id. Sessions belong to the working directory.

The app gives Gemini its own config folder (`GEMINI_CLI_HOME`), so the person's
own `~/.gemini` is left alone. Its settings.json names the maid MCP server as
`${MAID_MCP_URL}` with a `${MAID_MCP_TOKEN}` bearer header, values that each
run passes in its environment. A per-run settings file is not possible:
`GEMINI_CLI_SYSTEM_SETTINGS_PATH` is ignored unless its folder belongs to root.

`MONITOR_MAID_GEMINI` overrides the binary used for tests.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from monitor_maid.claude_build import ListedSession, RunResult, StreamEvent
from monitor_maid.executor import command_environment
from monitor_maid.registry import GEMINI_MODELS

_PROMPT_ARG_LIMIT = 80_000

SERVER_NAME = "maid"

_RESERVED_FLAGS = frozenset(
    {
        "-p",
        "--prompt",
        "-r",
        "--resume",
        "--session-id",
        "-m",
        "--model",
        "-o",
        "--output-format",
        "--approval-mode",
        "-y",
        "--yolo",
        "--skip-trust",
        "--allowed-mcp-server-names",
    }
)

_AUTH_MARKERS = (
    "auth method",
    "api key not valid",
    "api_key_invalid",
    "no longer supported",
    "permission denied",
    "unauthenticated",
    "login required",
)

# Noise Gemini prints to stderr on every run.
_STDERR_NOISE = (
    "256-color support not detected",
    "Ripgrep is not available",
)


class GeminiBuildError(Exception):
    """A gemini command that did not produce a usable reply."""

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
class RunSpec:
    """One headless prompt."""

    cwd: str
    prompt: str
    resume_id: str | None = None
    new_session_id: str | None = None
    model: str | None = None
    always_approve: bool = False
    # GEMINI_CLI_HOME for this run: the app's own Gemini config folder.
    home: str | None = None
    # Run with the maid MCP server from the home's settings. Its URL and token
    # go in `env` as MAID_MCP_URL and MAID_MCP_TOKEN.
    mcp: bool = False
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)


def _search_path() -> str:
    return command_environment().get("PATH") or os.defpath


def gemini_available() -> bool:
    """True when a gemini binary can be resolved. Does not start it."""
    override = os.environ.get("MONITOR_MAID_GEMINI", "").strip()
    if override:
        return Path(override).is_file()
    return shutil.which("gemini", path=_search_path()) is not None


def resolve_binary(binary: str | None = None) -> str:
    if binary:
        return binary
    override = os.environ.get("MONITOR_MAID_GEMINI", "").strip()
    if override:
        if not Path(override).is_file():
            raise GeminiBuildError(
                f"MONITOR_MAID_GEMINI does not point at a file: {override}", "not_found"
            )
        return override
    found = shutil.which("gemini", path=_search_path())
    if not found:
        raise GeminiBuildError(
            "gemini was not found on PATH. Install Gemini CLI "
            "(npm install -g @google/gemini-cli), then try again.",
            "not_found",
        )
    return found


def validate_directory(cwd: str) -> Path:
    text = (cwd or "").strip()
    if not text:
        raise GeminiBuildError("Choose a directory for the Gemini session.", "bad_args")
    path = Path(text).expanduser()
    if not path.is_dir():
        raise GeminiBuildError(f"Directory does not exist: {path}", "bad_args")
    return path.resolve()


def list_models() -> list[str]:
    return list(GEMINI_MODELS)


# --- the app's Gemini home ---------------------------------------------------


def home_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "gemini-home"


def home_settings(user_settings: Path | None = None) -> dict:
    """settings.json for the app's Gemini home.

    The sign-in method is copied from the person's own settings, defaulting
    to an API key, the one kind that works headless for a personal account.
    """
    auth_type = "gemini-api-key"
    source = user_settings if user_settings is not None else Path.home() / ".gemini" / "settings.json"
    try:
        raw = json.loads(Path(source).read_text(encoding="utf-8"))
        chosen = raw.get("security", {}).get("auth", {}).get("selectedType")
        if isinstance(chosen, str) and chosen and chosen != "oauth-personal":
            auth_type = chosen
    except (OSError, ValueError, AttributeError):
        pass
    return {
        "security": {"auth": {"selectedType": auth_type}},
        "mcpServers": {
            SERVER_NAME: {
                "httpUrl": "${MAID_MCP_URL}",
                "headers": {"Authorization": "Bearer ${MAID_MCP_TOKEN}"},
                # The app applies its own approval rules to every tool call.
                "trust": True,
                # Milliseconds. Slow approvals happen inside a tool call.
                "timeout": 30 * 60 * 1000,
            }
        },
    }


def ensure_home(home: Path, *, user_settings: Path | None = None) -> Path:
    """Create the home and write its settings. Returns the home folder."""
    folder = Path(home) / ".gemini"
    folder.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(home, 0o700)
    except OSError:
        pass
    target = folder / "settings.json"
    wanted = home_settings(user_settings)
    try:
        current = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = None
    if current != wanted:
        target.write_text(json.dumps(wanted, indent=2) + "\n", encoding="utf-8")
    return Path(home)


# --- running -----------------------------------------------------------------


def build_command(spec: RunSpec, binary: str, *, prompt_on_stdin: bool = False) -> list[str]:
    """Argv for one headless run. The prompt is an argument, never a shell string."""
    if spec.resume_id and spec.new_session_id:
        raise GeminiBuildError(
            "Use --resume for an existing session, or --session-id for a new one.",
            "bad_args",
        )
    # With the prompt on stdin, -p "" still forces headless mode; Gemini
    # appends -p to whatever stdin carries.
    command = [binary, "--skip-trust", "-p", "" if prompt_on_stdin else spec.prompt]
    command.extend(["--output-format", "stream-json"])
    # auto_edit matches Claude's acceptEdits. Shell commands still go through
    # the app; headless Gemini refuses tools that would ask.
    command.extend(["--approval-mode", "yolo" if spec.always_approve else "auto_edit"])
    command.extend(["--allowed-mcp-server-names", SERVER_NAME if spec.mcp else "none"])
    if spec.resume_id:
        command.extend(["--resume", spec.resume_id])
    elif spec.new_session_id:
        command.extend(["--session-id", spec.new_session_id])
    if spec.model:
        command.extend(["--model", spec.model])
    for part in spec.extra_args:
        if part in _RESERVED_FLAGS:
            raise GeminiBuildError(f"{part} is already set by Monitor Maid.", "bad_args")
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
    session_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
    if kind == "init":
        return StreamEvent(source="stdout", kind="system", session_id=session_id)
    if kind == "message":
        if payload.get("role") != "assistant":
            return None
        content = payload.get("content")
        return StreamEvent(source="stdout", kind="text", text=content if isinstance(content, str) else "")
    if kind == "tool_use":
        name = str(payload.get("tool_name") or "tool")
        return StreamEvent(source="stdout", kind="tool_call", text=f"tool: {name} started")
    if kind == "error":
        detail = _error_text(payload)
        return StreamEvent(source="stdout", kind="warning", text=detail)
    if kind == "result":
        if payload.get("status") not in (None, "success"):
            return StreamEvent(source="stdout", kind="error", text=_error_text(payload))
        return StreamEvent(source="stdout", kind="result")
    return None


def _error_text(payload: dict) -> str:
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("type") or "Gemini reported an error.")
    if isinstance(error, str) and error:
        return error
    message = payload.get("message")
    return str(message) if message else "Gemini reported an error."


def format_events(events: list[StreamEvent]) -> tuple[str, str]:
    """Chat text and the assistant text.

    Assistant `message` events are deltas; joined, they are the reply. Tool
    lines and errors sit underneath. Gemini's stderr is mostly retry traces,
    so it is shown only when the run fails.
    """
    chunks: list[str] = []
    notes: list[str] = []
    errors: list[str] = []
    for event in events:
        if event.kind == "text" and event.text:
            chunks.append(event.text)
        elif event.kind == "tool_call" and event.text:
            notes.append(event.text)
        elif event.kind == "error" and event.text:
            errors.append(event.text)
    answer = "".join(chunks).strip()
    parts: list[str] = []
    if answer:
        parts.append(answer)
    if notes:
        parts.append("\n".join(notes))
    if errors:
        parts.append("error:\n" + "\n".join(errors))
    return "\n\n".join(parts).strip(), answer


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
    env = {**command_environment(), **spec.env}
    if spec.home:
        env["GEMINI_CLI_HOME"] = spec.home
    try:
        process = subprocess.Popen(
            command,
            cwd=str(directory),
            env=env,
            stdin=subprocess.PIPE if prompt_on_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError as exc:
        raise GeminiBuildError(
            "gemini was not found on PATH. Install Gemini CLI, then try again.", "not_found"
        ) from exc
    except OSError as exc:
        raise GeminiBuildError(f"Could not start gemini: {exc}", "exit") from exc

    if prompt_on_stdin and process.stdin is not None:
        try:
            process.stdin.write(spec.prompt)
            process.stdin.close()
        except OSError as exc:
            process.kill()
            raise GeminiBuildError(f"Could not send the prompt to gemini: {exc}", "exit") from exc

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
    threads = [
        threading.Thread(target=_read_stdout, args=(process.stdout, publish), daemon=True),
        threading.Thread(target=_read_stderr, args=(process.stderr, publish), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    code = process.wait()
    with lock:
        snapshot = list(events)
    display, answer = format_events(snapshot)
    stderr = "\n".join(event.text.rstrip() for event in snapshot if event.kind == "stderr")
    session_id = _session_id_from(snapshot, spec)
    failed = [event.text for event in snapshot if event.kind == "error"]
    if code != 0 or (failed and not answer):
        kind = "auth" if _looks_like_auth(display, stderr) else "exit"
        raise GeminiBuildError(
            _failure_message(code, failed, stderr, kind),
            kind,
            session_id=session_id,
            text=answer,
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


def _session_id_from(events: list[StreamEvent], spec: RunSpec) -> str | None:
    for event in reversed(events):
        if event.session_id:
            return event.session_id
    return spec.resume_id or spec.new_session_id


def _read_stdout(pipe, publish: Callable[[StreamEvent], None]) -> None:
    for line in pipe:
        event = parse_stdout_line(line)
        if event is not None:
            publish(event)
    pipe.close()


def _read_stderr(pipe, publish: Callable[[StreamEvent], None]) -> None:
    for line in pipe:
        text = line.rstrip("\n")
        if text.strip() and not any(noise in text for noise in _STDERR_NOISE):
            publish(StreamEvent(source="stderr", kind="stderr", text=text))
    pipe.close()


def _failure_message(code: int, errors: list[str], stderr: str, kind: str) -> str:
    if kind == "auth":
        return (
            "Gemini is not signed in. Set GEMINI_API_KEY in your shell profile "
            "(a key from Google AI Studio), then try again."
        )
    if code == 55:
        return "Gemini refused the folder as untrusted (exit 55)."
    detail = errors[-1] if errors else (stderr.strip() or f"exit {code}")
    first = detail.strip().splitlines()[0] if detail.strip() else f"exit {code}"
    return f"Gemini exited {code}: {first}"


def _looks_like_auth(*chunks: str) -> bool:
    blob = "\n".join(chunks).lower()
    return any(marker in blob for marker in _AUTH_MARKERS)


# --- stored sessions ---------------------------------------------------------


def chats_dir(cwd: str, home: Path) -> Path | None:
    """Folder where Gemini keeps the sessions for `cwd`, from its projects.json."""
    directory = validate_directory(cwd)
    base = Path(home) / ".gemini"
    try:
        projects = json.loads((base / "projects.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    mapping = projects.get("projects") if isinstance(projects, dict) else None
    if not isinstance(mapping, dict):
        return None
    name = mapping.get(str(directory))
    if not isinstance(name, str) or not name:
        return None
    return base / "tmp" / name / "chats"


def _session_files(cwd: str, home: Path) -> list[tuple[str, Path]]:
    folder = chats_dir(cwd, home)
    if folder is None or not folder.is_dir():
        return []
    found = []
    for path in folder.glob("session-*.jsonl"):
        head = _first_record(path)
        session_id = str(head.get("sessionId") or "")
        if session_id:
            found.append((session_id, path))
    found.sort(key=lambda item: item[1].stat().st_mtime, reverse=True)
    return found


def _first_record(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            payload = json.loads(handle.readline() or "{}")
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _records(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if isinstance(payload, dict) and payload.get("type") in {"user", "gemini"}:
                rows.append(payload)
    return rows


def _record_text(record: dict) -> str:
    content = record.get("content")
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "".join(parts)


def list_sessions(cwd: str, *, home: Path, limit: int = 20) -> list[ListedSession]:
    """Gemini sessions stored for `cwd` in the app's Gemini home."""
    found: list[ListedSession] = []
    for session_id, path in _session_files(cwd, home)[: max(1, limit)]:
        head = _first_record(path)
        summary = ""
        for record in _records(path):
            text = _record_text(record).strip()
            if record.get("type") == "user" and text and not text.startswith("<session_context>"):
                # The first message carries the app's routing note before a rule.
                if text.startswith("[Monitor Maid]") and "\n---\n" in text:
                    text = text.split("\n---\n", 1)[1].strip()
                summary = text
                break
        updated = datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="minutes")
        found.append(
            ListedSession(
                session_id=session_id,
                created=str(head.get("startTime") or ""),
                updated=updated,
                status="stored",
                summary=summary.replace("\n", " ")[:160],
            )
        )
    return found


def _session_path(session_id: str, cwd: str, home: Path) -> Path:
    wanted = (session_id or "").strip()
    if not wanted:
        raise GeminiBuildError("There is no Gemini session.", "bad_args")
    for found_id, path in _session_files(cwd, home):
        if found_id == wanted:
            return path
    raise GeminiBuildError(f"Gemini session was not found: {wanted}", "not_found")


def export_session(session_id: str, output: Path, *, cwd: str, home: Path) -> Path:
    """Write the stored session as Markdown. The file must not already exist."""
    target = Path(output)
    if target.exists():
        raise GeminiBuildError("That export file already exists. Choose a new name.", "bad_args")
    source = _session_path(session_id, cwd, home)
    parts = [f"# Gemini session {session_id.strip()}", ""]
    for record in _records(source):
        text = _record_text(record).strip()
        if not text or text.startswith("<session_context>"):
            continue
        parts.extend([f"## {record['type']}", "", text, ""])
    target.write_text("\n".join(parts).rstrip() + "\n", encoding="utf-8")
    return target


def delete_session(session_id: str, *, cwd: str, home: Path) -> None:
    """Remove the stored session file. The wrapper history is left as it is."""
    _session_path(session_id, cwd, home).unlink()
