"""Headless Gemini CLI: command shape, stream-json parsing, the app's home, stored sessions."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from monitor_maid.gemini_build import (
    GeminiBuildError,
    RunSpec,
    build_command,
    delete_session,
    ensure_home,
    export_session,
    format_events,
    home_settings,
    list_sessions,
    parse_stdout_line,
    run_prompt,
)

SESSION = "f2f96b40-e122-4dfa-a9b7-85333aa61b35"

# Lines as Gemini CLI 0.72.0 printed them in a real run, MCP tools included.
REAL_STREAM = [
    {"type": "init", "timestamp": "t", "session_id": SESSION, "model": "flash-lite"},
    {"type": "message", "timestamp": "t", "role": "user", "content": "Call list_agents."},
    {"type": "tool_use", "timestamp": "t", "tool_name": "mcp_maid_list_agents",
     "tool_id": "x", "parameters": {}},
    {"type": "tool_result", "timestamp": "t", "tool_id": "x", "status": "success",
     "output": "Agents: @gemini"},
    {"type": "message", "timestamp": "t", "role": "assistant", "content": "Agents: @gemini,",
     "delta": True},
    {"type": "message", "timestamp": "t", "role": "assistant", "content": " @local.",
     "delta": True},
    {"type": "result", "timestamp": "t", "status": "success", "stats": {"total_tokens": 9}},
]


def test_build_command_is_headless_and_keeps_tools_closed_by_default():
    spec = RunSpec(cwd="/tmp", prompt="Hello", model="flash",
                   new_session_id="33333333-3333-4333-8333-333333333333")
    command = build_command(spec, "gemini")
    assert command[:4] == ["gemini", "--skip-trust", "-p", "Hello"]
    assert command[command.index("--output-format") + 1] == "stream-json"
    assert command[command.index("--approval-mode") + 1] == "auto_edit"
    assert command[command.index("--allowed-mcp-server-names") + 1] == "none"
    assert command[command.index("--model") + 1] == "flash"
    assert command[command.index("--session-id") + 1] == spec.new_session_id
    assert "--resume" not in command


def test_resume_yolo_and_mcp():
    spec = RunSpec(cwd="/tmp", prompt="go on", resume_id=SESSION, always_approve=True, mcp=True)
    command = build_command(spec, "gemini")
    assert command[command.index("--resume") + 1] == SESSION
    assert command[command.index("--approval-mode") + 1] == "yolo"
    assert command[command.index("--allowed-mcp-server-names") + 1] == "maid"
    with pytest.raises(GeminiBuildError):
        build_command(RunSpec(cwd="/tmp", prompt="x", resume_id="a", new_session_id="b"), "g")
    with pytest.raises(GeminiBuildError):
        build_command(RunSpec(cwd="/tmp", prompt="x", extra_args=["--yolo"]), "g")


def test_real_stream_gives_text_tools_and_session():
    events = [parse_stdout_line(json.dumps(line)) for line in REAL_STREAM]
    events = [event for event in events if event is not None]
    assert events[0].session_id == SESSION
    display, answer = format_events(events)
    assert answer == "Agents: @gemini, @local."
    assert "Call list_agents." not in display  # the echoed prompt is not the reply
    assert "tool: mcp_maid_list_agents started" in display


def test_error_result_is_shown():
    event = parse_stdout_line(json.dumps({
        "type": "result", "status": "error",
        "error": {"type": "Error", "message": "You have exhausted your daily quota."},
    }))
    display, answer = format_events([event])
    assert answer == ""
    assert "exhausted your daily quota" in display


def _fake_gemini(tmp_path: Path, lines: list[dict], *, code: int = 0, stderr: str = "") -> str:
    """A gemini stand-in that records its argv and environment, then prints lines."""
    script = tmp_path / "fake-gemini"
    record = tmp_path / "record.json"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"json.dump({{'argv': sys.argv, 'home': os.environ.get('GEMINI_CLI_HOME'),"
        f" 'url': os.environ.get('MAID_MCP_URL')}}, open({str(record)!r}, 'w'))\n"
        f"sys.stderr.write({stderr!r})\n"
        f"for line in {[json.dumps(line) for line in lines]!r}:\n"
        "    print(line, flush=True)\n"
        f"sys.exit({code})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def test_run_prompt_passes_the_home_and_hides_stderr_noise(tmp_path):
    binary = _fake_gemini(
        tmp_path, REAL_STREAM,
        stderr="Warning: 256-color support not detected.\nRipgrep is not available.\n",
    )
    updates = []
    spec = RunSpec(cwd=str(tmp_path), prompt="hi", home=str(tmp_path / "home"), mcp=True,
                   env={"MAID_MCP_URL": "http://127.0.0.1:1/mcp"})
    result = run_prompt(spec, updates.append, binary=binary)
    assert result.session_id == SESSION
    assert result.text == "Agents: @gemini, @local."
    assert "256-color" not in result.display and not result.stderr
    assert updates
    seen = json.loads((tmp_path / "record.json").read_text())
    assert seen["home"] == str(tmp_path / "home")
    assert seen["url"] == "http://127.0.0.1:1/mcp"


def test_a_failed_run_raises_with_the_error(tmp_path):
    lines = [REAL_STREAM[0], {"type": "result", "status": "error",
                              "error": {"message": "You have exhausted your daily quota."}}]
    binary = _fake_gemini(tmp_path, lines, code=1)
    with pytest.raises(GeminiBuildError) as caught:
        run_prompt(RunSpec(cwd=str(tmp_path), prompt="hi"), binary=binary)
    assert "daily quota" in str(caught.value)
    assert caught.value.session_id == SESSION


def test_missing_api_key_is_reported_as_sign_in(tmp_path):
    binary = _fake_gemini(
        tmp_path, [], code=1,
        stderr="Please set an Auth method in your settings.json or specify GEMINI_API_KEY\n",
    )
    with pytest.raises(GeminiBuildError) as caught:
        run_prompt(RunSpec(cwd=str(tmp_path), prompt="hi"), binary=binary)
    assert caught.value.kind == "auth"
    assert "GEMINI_API_KEY" in str(caught.value)


def test_home_settings_name_the_server_by_variables(tmp_path):
    user = tmp_path / "user-settings.json"
    user.write_text(json.dumps({"security": {"auth": {"selectedType": "oauth-personal"}}}))
    settings = home_settings(user)
    # A personal Google sign-in is refused headless, so the key is used instead.
    assert settings["security"]["auth"]["selectedType"] == "gemini-api-key"
    server = settings["mcpServers"]["maid"]
    assert server["httpUrl"] == "${MAID_MCP_URL}"
    assert server["headers"]["Authorization"] == "Bearer ${MAID_MCP_TOKEN}"
    user.write_text(json.dumps({"security": {"auth": {"selectedType": "vertex-ai"}}}))
    assert home_settings(user)["security"]["auth"]["selectedType"] == "vertex-ai"

    home = ensure_home(tmp_path / "home", user_settings=user)
    written = json.loads((home / ".gemini" / "settings.json").read_text())
    assert written == home_settings(user)
    assert os.stat(home).st_mode & 0o777 == 0o700


def _store_session(home: Path, cwd: Path) -> Path:
    base = home / ".gemini"
    chats = base / "tmp" / "proj" / "chats"
    chats.mkdir(parents=True)
    (base / "projects.json").write_text(json.dumps({"projects": {str(cwd.resolve()): "proj"}}))
    path = chats / "session-2026-12-05T11-18-f2f96b40.jsonl"
    rows = [
        {"sessionId": SESSION, "startTime": "2026-12-05T11:18:25.211Z", "kind": "main"},
        {"id": "1", "type": "user", "content": [{"text": "<session_context>\nsetup"}]},
        {"$set": {"lastUpdated": "x"}},
        {"id": "2", "type": "user",
         "content": [{"text": "[Monitor Maid] You are @gemini.\n---\n\nWhat is 6*7?"}]},
        {"id": "3", "type": "gemini", "content": "42"},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return path


def test_list_export_and_delete_sessions(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "work"
    cwd.mkdir()
    stored = _store_session(home, cwd)
    found = list_sessions(str(cwd), home=home)
    assert [(s.session_id, s.summary) for s in found] == [(SESSION, "What is 6*7?")]

    target = tmp_path / "out.md"
    export_session(SESSION, target, cwd=str(cwd), home=home)
    text = target.read_text()
    assert "What is 6*7?" in text and "## gemini\n\n42" in text
    assert "session_context" not in text
    with pytest.raises(GeminiBuildError):
        export_session(SESSION, target, cwd=str(cwd), home=home)

    delete_session(SESSION, cwd=str(cwd), home=home)
    assert not stored.exists()
    with pytest.raises(GeminiBuildError):
        delete_session(SESSION, cwd=str(cwd), home=home)
    other = tmp_path / "other"
    other.mkdir()
    assert list_sessions(str(other), home=home) == []
