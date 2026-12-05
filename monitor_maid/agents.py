"""Agents: the models taking part in one wrapper session.

An agent is a named participant. Its handle (``local``, ``claude``, ``grok``,
``local2`` …) is how people and other models address it, for example in a
``maid-to:claude`` fence. The handle stays when the model behind it changes,
so switching the local model keeps that agent's conversation.

Two kinds of backend exist:

- stateless (Ollama): the wrapper rebuilds the conversation from the turns
  stored under the agent's handle on every call.
- session (Grok Build, Claude Code, Gemini CLI): the CLI keeps its own history. The
  wrapper sends only the new message and resumes ``external_id``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Backend:
    name: str
    label: str
    actor: str
    stateless: bool


BACKENDS: dict[str, Backend] = {
    "ollama": Backend("ollama", "Ollama", "local_llm", stateless=True),
    "grok": Backend("grok", "Grok Build", "grok", stateless=False),
    "claude": Backend("claude", "Claude", "claude", stateless=False),
    "gemini": Backend("gemini", "Gemini", "gemini", stateless=False),
}

# Backends whose CLI keeps the conversation. Their actor names match.
SESSION_BACKENDS = frozenset(name for name, spec in BACKENDS.items() if not spec.stateless)

_DEFAULT_HANDLE = {"ollama": "local", "grok": "grok", "claude": "claude", "gemini": "gemini"}

_HANDLE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")


@dataclass
class Agent:
    session_id: str
    handle: str
    backend: str
    model: str = ""
    external_id: str = ""
    pending_id: str = ""
    always_approve: bool = False
    created_at: str = ""

    @property
    def spec(self) -> Backend:
        return BACKENDS[self.backend]

    @property
    def stateless(self) -> bool:
        return self.spec.stateless

    @property
    def actor(self) -> str:
        return self.spec.actor

    def label(self) -> str:
        model = f" · {self.model}" if self.model else ""
        return f"@{self.handle} ({self.spec.label}{model})"


def valid_handle(handle: str) -> bool:
    return bool(_HANDLE.match(handle or ""))


def default_handle(backend: str, taken: set[str] | frozenset[str] = frozenset()) -> str:
    """``local``, ``claude`` or ``grok``, with a number when that one is taken."""
    base = _DEFAULT_HANDLE.get(backend, backend)
    if base not in taken:
        return base
    number = 2
    while f"{base}{number}" in taken:
        number += 1
    return f"{base}{number}"


def legacy_agent(actor: str, visible_to_local: bool, metadata: dict | None) -> str:
    """The handle a turn belongs to when it was stored without one.

    Rows written before agents existed only say whether the local model may
    see them. Grok and Claude rows belong to those agents. A user turn hidden
    from the local model was sent to the channel in its metadata. A hidden
    host notice belongs to nobody.
    """
    if actor in SESSION_BACKENDS:
        return actor
    if visible_to_local:
        return "local"
    if actor == "user":
        channel = str((metadata or {}).get("channel") or "grok")
        return channel if channel in SESSION_BACKENDS else "grok"
    return ""
