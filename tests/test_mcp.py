"""Monitor Maid as an MCP server: the protocol, and tool calls nested in a Claude run."""

import json
import os
from pathlib import Path

import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6")

from PyQt6.QtCore import QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from monitor_maid.claude_build import RunResult
from monitor_maid.config import Settings
from monitor_maid.db import Database
from monitor_maid.mcp_server import TOOL_NAMES, Caller, McpServer, ToolResult
from monitor_maid.models import ApprovalResult, LLMReply
from monitor_maid.ollama_client import OllamaClient
from monitor_maid.orchestrator import Orchestrator


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _post(server, token, message):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.post(server.url, json=message, headers=headers, timeout=10)


def test_protocol_and_tokens():
    seen = []

    def handler(caller, name, args):
        seen.append((caller, name, args))
        return ToolResult("pong")

    server = McpServer(handler)
    try:
        token = server.issue(Caller("s1", "claude"))
        init = _post(server, token, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-03-26"}})
        assert init.json()["result"]["protocolVersion"] == "2025-03-26"
        note = _post(server, token, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert note.status_code == 202
        listed = _post(server, token, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tuple(t["name"] for t in listed.json()["result"]["tools"]) == TOOL_NAMES
        called = _post(server, token, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                       "params": {"name": "list_agents", "arguments": {}}})
        assert called.json()["result"] == {
            "content": [{"type": "text", "text": "pong"}],
            "isError": False,
        }
        assert seen == [(Caller("s1", "claude"), "list_agents", {})]
        assert _post(server, None, {"jsonrpc": "2.0", "id": 4, "method": "ping"}).status_code == 401
        server.revoke(token)
        assert _post(server, token, {"jsonrpc": "2.0", "id": 5, "method": "ping"}).status_code == 401
        config = json.loads(server.client_config("abc"))["mcpServers"]["maid"]
        assert config == {
            "type": "http",
            "url": server.url,
            "headers": {"Authorization": "Bearer abc"},
        }
    finally:
        server.stop()


class _Hooks:
    def __init__(self):
        self.forwards = []
        self.approvals = []
        self.accept = True

    def open_forward(self, request, on_done):
        self.forwards.append((request.source, request.target, request.kind))
        QTimer.singleShot(0, lambda: on_done(self.accept))

    def open_approval(self, request, on_done):
        self.approvals.append(request.command)
        result = ApprovalResult("approve", request.command, request.path,
                                request.file_content, request.cwd)
        QTimer.singleShot(0, lambda: on_done(result))

    def show_blocked(self, request, on_done):
        QTimer.singleShot(0, on_done)


def _orchestrator(tmp_path, route_mode="auto_n", route_limit=4):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    settings = Settings.load(db)
    settings.default_route_mode = route_mode
    settings.default_route_limit = route_limit
    settings.save(db)
    hooks = _Hooks()
    orc = Orchestrator(db, hooks, cwd=str(tmp_path), process_log_dir=tmp_path)
    orc.new_session(cwd=str(tmp_path))
    orc.ensure_agent("claude", "claude", "haiku")
    return db, orc, hooks


def _wait_idle(orc, qapp):
    for _ in range(400):
        qapp.processEvents()
        if not orc.busy and not orc.queue:
            return
        QTest.qWait(25)
    raise AssertionError("orchestrator stayed busy")


def _fake_claude(monkeypatch, calls, specs, tool_results):
    """A Claude run that makes tool calls over HTTP, as claude -p would."""

    def run(spec, on_update=None):
        specs.append(spec)
        config = json.loads(spec.extra_args[spec.extra_args.index("--mcp-config") + 1])
        server = config["mcpServers"]["maid"]
        for name, args in calls:
            reply = httpx.post(
                server["url"],
                headers=server["headers"],
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": args}},
                timeout=30,
            )
            tool_results.append(reply.json()["result"])
        return RunResult(0, "claude-session", "All done.", "All done.", "")

    monkeypatch.setattr("monitor_maid.orchestrator.run_claude_prompt", run)


def test_delegate_tool_runs_local_inside_the_claude_run(tmp_path, qapp, monkeypatch):
    (tmp_path / "notes.md").write_text("Z" * 2000)
    db, orc, hooks = _orchestrator(tmp_path)
    specs, tool_results = [], []
    _fake_claude(
        monkeypatch,
        [("list_agents", {}), ("delegate_to_local", {"task": "Summarise notes.md"})],
        specs,
        tool_results,
    )
    local_replies = iter([
        '```maid-exec\n{"op":"read_file","path":"notes.md"}\n```\nGuess: it is about bees.',
        "It is two thousand Zs.",
    ])
    monkeypatch.setattr(OllamaClient, "chat",
                        lambda self, model, messages, timeout: LLMReply(next(local_replies)))

    assert orc.send("claude", "Have local summarise notes.md.")
    _wait_idle(orc, qapp)

    spec = specs[0]
    assert "--allowedTools" in spec.extra_args
    assert spec.env["MCP_TOOL_TIMEOUT"]
    assert "delegate_to_local" in spec.prompt  # the preamble mentions the tools
    roster, delegated = tool_results
    assert "@local" in roster["content"][0]["text"]
    text = delegated["content"][0]["text"]
    assert delegated["isError"] is False
    assert "@local replied:\nIt is two thousand Zs." in text
    # The delegating model gets the start of the output, not the whole file.
    assert "Z" * 300 in text and "Z" * 301 not in text
    # A route hop and a results hop; the outcome went back as the tool result.
    assert hooks.forwards == []
    session = orc.current()
    assert session.route_used == 2
    turns = db.list_turns(session.id)
    kinds = [(t.actor, t.kind, t.agent) for t in turns]
    assert ("system", "host_report", "claude") in kinds
    assert kinds[-1] == ("claude", "message", "claude")
    guess = next(t for t in turns if t.agent == "local" and t.actor == "local_llm")
    assert "bees" not in guess.content
    assert orc._live_runs == set()
    orc.stop_mcp()
    db.close()


def test_run_on_host_and_an_exhausted_budget(tmp_path, qapp, monkeypatch):
    db, orc, hooks = _orchestrator(tmp_path, route_limit=1)
    specs, tool_results = [], []
    _fake_claude(
        monkeypatch,
        [
            ("run_on_host", {"op": "shell", "command": "echo hi"}),
            ("delegate_to_local", {"task": "anything"}),
            ("delegate_to_local", {"task": "x", "agent": "claude"}),
        ],
        specs,
        tool_results,
    )
    hooks.accept = False

    assert orc.send("claude", "Run echo.")
    _wait_idle(orc, qapp)

    ran, refused, wrong_agent = tool_results
    assert ran["isError"] is False
    assert "stdout:\nhi" in ran["content"][0]["text"]
    assert hooks.approvals == ["echo hi"]
    # The first call used the only automatic hop. The user then declined.
    assert hooks.forwards == [("claude", "local", "route")]
    assert refused["isError"] is True
    assert "was not sent" in refused["content"][0]["text"]
    assert wrong_agent["isError"] is True
    assert "not a local model" in wrong_agent["content"][0]["text"]
    orc.stop_mcp()
    db.close()


def test_a_call_after_the_run_ended_is_refused(tmp_path, qapp):
    import threading

    db, orc, _hooks = _orchestrator(tmp_path)
    server = orc._ensure_mcp()
    token = server.issue(Caller(orc.session_id, "claude"))
    out = []
    thread = threading.Thread(target=lambda: out.append(_post(
        server, token, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "list_agents", "arguments": {}}})))
    thread.start()
    # The GUI thread answers, so pump events while the HTTP call waits.
    for _ in range(200):
        qapp.processEvents()
        if out:
            break
        QTest.qWait(25)
    thread.join(5)
    result = out[0].json()["result"]
    assert result["isError"] is True
    assert "no longer active" in result["content"][0]["text"]
    orc.stop_mcp()
    db.close()


def test_local_chat_is_trimmed_to_its_context(tmp_path, qapp, monkeypatch):
    db, orc, _hooks = _orchestrator(tmp_path)
    sent, statuses = [], []
    orc.status_message.connect(statuses.append)
    monkeypatch.setattr(OllamaClient, "context_size", lambda self, model: 2048)

    def chat(self, model, messages, timeout):
        sent.append(messages)
        return LLMReply("ok " + "r" * 1500)

    monkeypatch.setattr(OllamaClient, "chat", chat)
    for i in range(6):
        assert orc.send("local", f"message {i} " + "m" * 1500)
        _wait_idle(orc, qapp)

    first, last = sent[0], sent[-1]
    assert len(first) == 2
    assert "left out" in last[0]["content"]
    assert last[-1]["content"].startswith("message 5 ")
    assert all("message 0 " not in m["content"] for m in last)
    assert any("to fit a 2048-token context" in text for text in statuses)
    orc.stop_mcp()
    db.close()


def test_grok_runs_get_the_tools_through_an_agent_file(tmp_path, qapp, monkeypatch):
    import re
    from pathlib import Path

    from monitor_maid.grok_build import RunResult as GrokResult

    monkeypatch.setattr("monitor_maid.orchestrator.grok_available", lambda: True)
    db, orc, _hooks = _orchestrator(tmp_path)
    orc.ensure_agent("grok", "grok", "grok-4.7")
    seen = {}

    def fake_grok(spec, on_update=None):
        path = Path(spec.extra_args[spec.extra_args.index("--agent") + 1])
        text = path.read_text()
        seen["mode"] = path.stat().st_mode & 0o777
        seen["path"] = path
        url = re.search(r"url: (\S+)", text).group(1)
        token = re.search(r"Authorization: (Bearer \S+)", text).group(1)
        reply = httpx.post(url, headers={"Authorization": token}, timeout=30, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_agents", "arguments": {}}})
        seen["result"] = reply.json()["result"]
        seen["prompt"] = spec.prompt
        return GrokResult(0, "grok-session", "done", "done", "")

    monkeypatch.setattr("monitor_maid.orchestrator.run_prompt", fake_grok)
    assert orc.send("grok", "Who is here?")
    _wait_idle(orc, qapp)

    assert seen["result"]["isError"] is False
    assert "@grok" in seen["result"]["content"][0]["text"]
    assert seen["mode"] == 0o600
    assert not seen["path"].exists()  # removed when the run ended
    assert "delegate_to_local" in seen["prompt"]
    assert orc._live_runs == set()
    orc.stop_mcp()
    db.close()


def test_gemini_runs_get_the_tools_through_their_home(tmp_path, qapp, monkeypatch):
    from monitor_maid.claude_build import RunResult as GeminiResult

    db, orc, _hooks = _orchestrator(tmp_path)
    orc.ensure_agent("gemini", "gemini", "flash")
    seen = {}

    def fake_gemini(spec, on_update=None):
        settings = json.loads((Path(spec.home) / ".gemini" / "settings.json").read_text())
        server = settings["mcpServers"]["maid"]
        # Gemini expands these from the run's environment.
        url = server["httpUrl"].replace("${MAID_MCP_URL}", spec.env["MAID_MCP_URL"])
        auth = server["headers"]["Authorization"].replace(
            "${MAID_MCP_TOKEN}", spec.env["MAID_MCP_TOKEN"]
        )
        reply = httpx.post(url, headers={"Authorization": auth}, timeout=30, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_agents", "arguments": {}}})
        seen.update(result=reply.json()["result"], spec=spec)
        return GeminiResult(0, "gemini-session", "done", "done", "")

    monkeypatch.setattr("monitor_maid.orchestrator.run_gemini_prompt", fake_gemini)
    assert orc.send("gemini", "Who is here?")
    _wait_idle(orc, qapp)

    assert seen["result"]["isError"] is False
    assert "@gemini" in seen["result"]["content"][0]["text"]
    spec = seen["spec"]
    assert spec.mcp is True and spec.model == "flash"
    assert Path(spec.home).parent == tmp_path  # beside the database
    assert "delegate_to_local" in spec.prompt
    assert orc.agent("gemini").external_id == "gemini-session"
    turns = db.list_turns(orc.current().id)
    assert (turns[-1].actor, turns[-1].agent) == ("gemini", "gemini")
    assert orc._live_runs == set()
    orc.stop_mcp()
    db.close()
