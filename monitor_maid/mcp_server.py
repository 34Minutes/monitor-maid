"""Monitor Maid as an MCP server for the Claude runs it starts.

The server speaks the streamable HTTP transport of MCP on 127.0.0.1, with
JSON responses only. It is the small part of the protocol a tool server
needs: initialize, ping, tools/list and tools/call. Standard library only,
so the packaged app needs no new dependency.

Each Claude or Grok run gets its own bearer token. The token says which session and
which agent is calling, and it stops working when the run ends.

Tool calls arrive on HTTP threads. They are handed to a callback, which must
block until it has a result. The orchestrator answers them on the GUI thread.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("monitor_maid.mcp")

SERVER_NAME = "maid"
PROTOCOL_VERSION = "2025-06-18"
# Requests larger than this are refused before they are read.
_MAX_BODY = 1_000_000


@dataclass(frozen=True)
class Caller:
    """Who is calling: one agent in one wrapper session."""

    session_id: str
    handle: str


@dataclass
class ToolResult:
    text: str
    is_error: bool = False


_RUN_ON_HOST_SCHEMA = {
    "type": "object",
    "properties": {
        "op": {
            "type": "string",
            "enum": ["shell", "read_file", "write_file", "start_process", "stop_process"],
            "description": "What to do on the user's computer.",
        },
        "command": {"type": "string", "description": "For shell and start_process."},
        "cwd": {"type": "string", "description": "Working directory. Optional."},
        "path": {"type": "string", "description": "For read_file and write_file."},
        "content": {"type": "string", "description": "For write_file."},
        "pid": {"type": "integer", "description": "For stop_process."},
    },
    "required": ["op"],
    "additionalProperties": False,
}

TOOLS = [
    {
        "name": "delegate_to_local",
        "description": (
            "Hand one self-contained task to a free local model on this computer and "
            "wait for its answer. Use it for reading or summarising files, searching, "
            "and running commands and reporting their output, so long inputs do not "
            "pass through you. The local model sees only this task and its own earlier "
            "chat, and may run host commands, subject to the user's approval rules. "
            "Returns its reply and a short report of the commands it ran. Each call "
            "counts against the user's hand-off budget."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "The task, written as a normal user message.",
                },
                "agent": {
                    "type": "string",
                    "description": "Handle of the local agent. Default: local.",
                },
            },
            "required": ["task"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_on_host",
        "description": (
            "Ask Monitor Maid to run one action on the user's computer, through its "
            "denylist and approval rules. The user may be asked first and may refuse. "
            "Counts against the user's hand-off budget."
        ),
        "inputSchema": _RUN_ON_HOST_SCHEMA,
    },
    {
        "name": "list_agents",
        "description": "List the agents in this Monitor Maid session and their models.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]

TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)

Handler = Callable[[Caller, str, dict], ToolResult]


class McpServer:
    """Serves the tools on 127.0.0.1 until stop() is called."""

    def __init__(self, handler: Handler, *, port: int = 0):
        self._handler = handler
        self._tokens: dict[str, Caller] = {}
        self._lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", port), _make_request_handler(self))
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="monitor-maid-mcp", daemon=True
        )
        self._thread.start()
        log.info("MCP server listening on port %s", self.port)

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    # --- tokens -----------------------------------------------------------

    def issue(self, caller: Caller) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._tokens[token] = caller
        return token

    def revoke(self, token: str) -> None:
        with self._lock:
            self._tokens.pop(token, None)

    def caller(self, token: str) -> Caller | None:
        with self._lock:
            return self._tokens.get(token)

    def client_config(self, token: str) -> str:
        """JSON for `claude --mcp-config`."""
        return json.dumps(
            {
                "mcpServers": {
                    SERVER_NAME: {
                        "type": "http",
                        "url": self.url,
                        "headers": {"Authorization": f"Bearer {token}"},
                    }
                }
            }
        )

    # --- JSON-RPC ---------------------------------------------------------

    def dispatch(self, caller: Caller, message: dict) -> dict | None:
        """One JSON-RPC message. Returns the response, or None for a notification."""
        method = message.get("method")
        msg_id = message.get("id")
        if msg_id is None:
            return None
        params = message.get("params") or {}
        if method == "initialize":
            wanted = params.get("protocolVersion") or PROTOCOL_VERSION
            return _result(
                msg_id,
                {
                    "protocolVersion": wanted,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "monitor-maid", "version": "1"},
                },
            )
        if method == "ping":
            return _result(msg_id, {})
        if method == "tools/list":
            return _result(msg_id, {"tools": TOOLS})
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if name not in TOOL_NAMES or not isinstance(arguments, dict):
                return _error(msg_id, -32602, f"Unknown tool {name!r}.")
            try:
                outcome = self._handler(caller, name, arguments)
            except Exception as exc:  # noqa: BLE001 — reported to the model as a tool error
                log.exception("tool %s failed", name)
                outcome = ToolResult(f"Monitor Maid failed while running {name}: {exc}", True)
            return _result(
                msg_id,
                {
                    "content": [{"type": "text", "text": outcome.text}],
                    "isError": outcome.is_error,
                },
            )
        return _error(msg_id, -32601, f"Method not found: {method}")


def grok_agent_definition(server: "McpServer", token: str) -> str:
    """A Grok agent file that adds the maid server to one run.

    Grok has no per-run MCP flag, and its GROK_CONFIG overlay does not take
    MCP servers. An agent definition passed with --agent does. With no body,
    Grok keeps its own prompt and tools, less a few hundred tokens of its
    default agent's extras (checked with grok 1.0.92).
    """
    return (
        "---\n"
        "name: maid\n"
        "description: Grok running inside Monitor Maid\n"
        "mcpServers:\n"
        f"  - {SERVER_NAME}:\n"
        "      type: http\n"
        f"      url: {server.url}\n"
        "      headers:\n"
        f"        Authorization: Bearer {token}\n"
        "---\n"
    )


def write_grok_agent(server: "McpServer", token: str) -> Path:
    """Write the agent file for one run. Only this user can read it; the caller deletes it."""
    handle, path = tempfile.mkstemp(prefix="maid-grok-", suffix=".md")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(grok_agent_definition(server, token))
    return Path(path)


def _result(msg_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _make_request_handler(server: McpServer):
    class RequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002 — BaseHTTPRequestHandler's name
            log.debug("mcp http: " + format, *args)

        def _send(self, status: int, body: bytes = b"", content_type: str = "application/json"):
            self.send_response(status)
            if body:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _authorised(self) -> Caller | None:
            header = self.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return None
            return server.caller(header[len("Bearer "):].strip())

        def do_GET(self):  # noqa: N802 — http.server's name
            # No server-to-client stream is offered.
            self._send(405)

        def do_DELETE(self):  # noqa: N802
            self._send(405)

        def do_POST(self):  # noqa: N802
            if self.path.split("?", 1)[0] != "/mcp":
                self._send(404)
                return
            caller = self._authorised()
            if caller is None:
                self._send(401)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > _MAX_BODY:
                self._send(413)
                return
            try:
                payload = json.loads(self.rfile.read(length) or b"null")
            except json.JSONDecodeError:
                body = json.dumps(_error(None, -32700, "Parse error")).encode()
                self._send(400, body)
                return
            batch = payload if isinstance(payload, list) else [payload]
            replies = [
                reply
                for message in batch
                if isinstance(message, dict)
                for reply in [server.dispatch(caller, message)]
                if reply is not None
            ]
            if not replies:
                self._send(202)
                return
            out = replies if isinstance(payload, list) else replies[0]
            self._send(200, json.dumps(out).encode())

    return RequestHandler
