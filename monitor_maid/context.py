"""Build model payloads and decide whether a session is worth summarising.

The local model receives only turns marked visible. Grok turns are forced
invisible at the database, and this module filters them again.
Grok sees the local transcript as quoted text, never as its own assistant turns.
"""

from __future__ import annotations

from dataclasses import replace

from monitor_maid.models import (
    NO_SUBSTANTIAL,
    HistoryItem,
    Prompt,
    Summary,
    Turn,
)
from monitor_maid.instructions import scrub_relay
from monitor_maid.prompts import (
    GROK_SYSTEM_PROMPT,
    NOTE_SYSTEM_PROMPT,
    PROMPT_INSTRUCTION,
    SUMMARY_INSTRUCTION,
    local_system_prompt,
)


def is_local_context(turn: Turn, agent: str = "local") -> bool:
    """True when this turn is part of the conversation of a stateless agent."""
    if turn.actor in {"grok", "claude"}:
        return False
    if turn.agent:
        return turn.agent == agent
    return agent == "local" and bool(turn.visible_to_local)


# Turns that carry the conversation, from any agent.
_TALK_ACTORS = {"user", "local_llm", "grok", "claude"}
_TALK_KINDS = {"message", "relay", "prompt"}


def shutdown_plan(turns: list[Turn]) -> str:
    """Return 'skip', 'note', or 'ask'.

    skip: nothing was stored; the caller may delete the empty session.
    note: something was stored, but it is too thin to send to the model.
    ask: ask the local model for a summary.

    Every agent's conversation counts, so a session spent with Claude or
    Grok is summarised too.
    """
    if not turns:
        return "skip"
    talk = [
        turn
        for turn in turns
        if turn.actor in _TALK_ACTORS and turn.kind in _TALK_KINDS
    ]
    text = "".join(turn.content.strip() for turn in talk)
    if len(text) >= 80 and any(turn.actor == "user" for turn in talk):
        return "ask"
    return "note"


def build_local_messages(
    turns: list[Turn],
    *,
    cwd: str | None = None,
    agent: str = "local",
) -> list[dict[str, str]]:
    """Chat messages for one stateless agent, rebuilt from its own turns."""
    messages: list[dict[str, str]] = [
        {"role": "system", "content": local_system_prompt(cwd)}
    ]
    for turn in turns:
        if not is_local_context(turn, agent):
            continue
        if turn.kind in {"summary", "conclusion", "review", "verification", "refusal", "host_report"}:
            # Shutdown notes are not part of the live chat the model continues.
            # A reply marked as a prompt stays in the conversation.
            continue
        if turn.actor == "local_llm":
            messages.append({"role": "assistant", "content": turn.content})
        elif turn.actor == "user":
            messages.append({"role": "user", "content": turn.content})
        elif turn.actor == "system":
            messages.append({"role": "user", "content": "[host]\n" + turn.content})
    return messages


# Characters of session transcript sent for a summary or prompt. Ollama's
# default context is a few thousand tokens and it drops the start of a longer
# input without saying so. Keep the newest turns that fit instead.
NOTE_BUDGET = 12_000
# Command output is clipped harder than conversation.
_OUTPUT_CLIP = 600


def session_transcript(turns: list[Turn], budget: int = NOTE_BUDGET) -> str:
    """Every agent's conversation as quoted text, newest turns kept.

    Used for summaries and prompts, which cover the whole session. It is
    never added to an agent's own chat.
    """
    chosen: list[Turn] = []
    for turn in turns:
        if turn.actor in _TALK_ACTORS and turn.kind in _TALK_KINDS:
            chosen.append(turn)
        elif turn.kind == "command_result":
            chosen.append(replace(turn, content=_clip(turn.content, _OUTPUT_CLIP)))
    kept, omitted = take_tail(chosen, budget)
    blocks = [f"[{_speaker(turn)}]\n{turn.content.strip()}" for turn in kept]
    body = "\n\n".join(blocks) if blocks else "(nothing yet)"
    if omitted:
        return "(Earlier turns omitted for length.)\n\n" + body
    return body


def _speaker(turn: Turn) -> str:
    handle = f"@{turn.agent}" if turn.agent else ""
    if turn.actor == "user":
        if turn.kind == "relay":
            source = turn.metadata.get("from") or "another agent"
            return f"@{source} to {handle or 'an agent'}"
        return f"User to {handle}" if handle else "User"
    if turn.actor == "system":
        return f"Host, for {handle}" if handle else "Host"
    names = {"local_llm": "local model", "grok": "Grok", "claude": "Claude"}
    return handle or names.get(turn.actor, turn.actor)


def _note_messages(turns: list[Turn], instruction: str, cwd: str | None) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": NOTE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                "Session transcript. Several models may have taken part; each turn "
                "is labelled with who wrote it.\n\n"
                + session_transcript(turns)
                + "\n\n---\n\n"
                + instruction
            ),
        },
    ]


# Rough characters per token. Code and non-English text run denser than
# English prose, so this errs toward trimming too much.
CHARS_PER_TOKEN = 3
# Role markers and template tokens around each message.
_MESSAGE_OVERHEAD = 8
TRIM_NOTE = "Earlier messages in this chat were left out to fit the model's context."
_CUT_MARK = "…(the start of this message was cut to fit the model's context)\n"


def estimate_tokens(message: dict[str, str]) -> int:
    return len(message.get("content") or "") // CHARS_PER_TOKEN + _MESSAGE_OVERHEAD


def reply_reserve(context_tokens: int) -> int:
    """Tokens left free for the model's answer."""
    return min(4096, max(256, context_tokens // 4))


def fit_messages(
    messages: list[dict[str, str]], context_tokens: int
) -> tuple[list[dict[str, str]], str]:
    """Keep the system message and the newest messages that fit the context.

    Ollama drops the start of a chat that is too long, which usually means
    the system prompt. This drops whole old messages instead, tells the
    model so, and keeps the end of the newest message if that alone is too
    long. Returns the messages and a note for the person, empty if nothing
    was left out.
    """
    budget = context_tokens - reply_reserve(context_tokens)
    if sum(estimate_tokens(m) for m in messages) <= budget:
        return messages, ""
    has_system = bool(messages) and messages[0].get("role") == "system"
    system = dict(messages[0]) if has_system else {"role": "system", "content": ""}
    system["content"] = (system["content"] + "\n\n" + TRIM_NOTE).strip()
    rest = messages[1:] if has_system else messages
    used = estimate_tokens(system)
    kept: list[dict[str, str]] = []
    cut = False
    for message in reversed(rest):
        size = estimate_tokens(message)
        if used + size <= budget:
            kept.append(message)
            used += size
            continue
        if not kept:
            room = (budget - used - _MESSAGE_OVERHEAD) * CHARS_PER_TOKEN - len(_CUT_MARK)
            tail = message["content"][-room:] if room > 0 else ""
            kept.append({**message, "content": _CUT_MARK + tail})
            cut = True
        break
    kept.reverse()
    # A chat should not open with the model's own reply.
    while len(kept) > 1 and kept[0].get("role") == "assistant":
        kept.pop(0)
    dropped = len(rest) - len(kept)
    parts = []
    if dropped:
        parts.append(f"left out {dropped} earlier message{'s' if dropped != 1 else ''}")
    if cut:
        parts.append("cut the start of the newest message")
    note = (" and ".join(parts) + f" to fit a {context_tokens}-token context.").capitalize()
    return [system, *kept], note


def summary_messages(turns: list[Turn], *, cwd: str | None = None) -> list[dict[str, str]]:
    return _note_messages(turns, SUMMARY_INSTRUCTION, cwd)


def prompt_messages(turns: list[Turn], *, cwd: str | None = None) -> list[dict[str, str]]:
    return _note_messages(turns, PROMPT_INSTRUCTION, cwd)


def grok_prompt_messages(turns: list[Turn], *, budget: int) -> list[dict[str, str]]:
    """Ask Grok for one prompt. The local transcript is quoted, not a relay."""
    transcript = format_transcript(turns, budget)
    return [
        {"role": "system", "content": GROK_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                PROMPT_INSTRUCTION
                + "\n\nLocal transcript (the local model cannot see you):\n\n"
                + transcript
            ),
        },
    ]


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 20].rstrip() + "\n…(truncated)"


def take_tail(turns: list[Turn], budget: int) -> tuple[list[Turn], bool]:
    """Keep the newest turns that fit in `budget` characters of content."""
    if budget < 500:
        budget = 500
    chosen: list[Turn] = []
    size = 0
    omitted = False
    for turn in reversed(turns):
        piece = len(turn.content) + 48
        if chosen and size + piece > budget:
            omitted = True
            break
        if not chosen and piece > budget:
            clipped = replace(turn, content=_clip(turn.content, budget - 48))
            return [clipped], True
        chosen.append(turn)
        size += piece
    chosen.reverse()
    return chosen, omitted


def format_transcript(turns: list[Turn], budget: int) -> str:
    visible = [turn for turn in turns if is_local_context(turn)]
    kept, omitted = take_tail(visible, budget)
    lines = []
    for turn in kept:
        label = {"user": "User", "local_llm": "Local model", "system": "Host"}.get(
            turn.actor, turn.actor
        )
        lines.append(f"[{label} {turn.created_at}]\n{turn.content}")
    body = "\n\n".join(lines) if lines else "(no local transcript yet)"
    if omitted:
        return "(Earlier local turns omitted for length.)\n\n" + body
    return body


def _grok_channel(turns: list[Turn]) -> list[Turn]:
    channel = [
        turn
        for turn in turns
        if turn.actor == "grok" or (turn.actor == "user" and not turn.visible_to_local)
    ]
    return [turn for turn in channel if turn.kind not in {"review"}]


def build_grok_input(
    turns: list[Turn],
    *,
    budget: int,
    extra_question: str | None = None,
) -> list[dict[str, str]]:
    """Responses API input. Local replies are quoted, not sent as role=assistant."""
    transcript = format_transcript(turns, budget)
    messages: list[dict[str, str]] = [
        {"role": "system", "content": GROK_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": "Local transcript (the local model cannot see you):\n\n" + transcript,
        },
    ]
    channel, channel_omitted = take_tail(_grok_channel(turns), max(2000, budget // 2))
    if channel_omitted:
        messages.append(
            {
                "role": "user",
                "content": "(Earlier Grok-side turns omitted for length.)",
            }
        )
    for turn in channel:
        if turn.actor == "grok":
            messages.append({"role": "assistant", "content": turn.content})
        else:
            messages.append({"role": "user", "content": turn.content})
    if extra_question:
        messages.append({"role": "user", "content": extra_question})
    return messages


def build_review_input(turns: list[Turn], command: str, *, budget: int) -> list[dict[str, str]]:
    transcript = format_transcript(turns, min(budget, 12000))
    question = (
        "Evaluate this proposed host command for safety and correctness.\n"
        f"Command:\n{command}\n\n"
        "Local transcript for context:\n"
        f"{transcript}\n\n"
        "Reply in exactly this shape:\n"
        "VERDICT: safe|unsafe|unsure\n"
        "REASONS: <short>\n"
        "Do not provide a more dangerous command."
    )
    return [
        {"role": "system", "content": GROK_SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]


_DRAFT_LABELS = {
    "question": "Question",
    "answer": "Answer",
    "summary": "Summary",
    "prompt": "Prompt",
    "conclusion": "Prompt",
    "grok": "Note",
    "claude": "Note",
}


def seed_draft(items: list[HistoryItem]) -> str:
    """Text for the input box when a new session starts from selected history.

    One item is the text itself, so it can be edited and then sent. Several
    items stay in order, each with a label. A Grok note has a leading
    attribution removed, because this text may be sent to the local model.
    """
    blocks: list[tuple[str, str]] = []
    for item in items:
        text = (item.content or "").strip()
        if item.kind in {"grok", "claude"}:
            text = scrub_relay(text).strip()
        if not text:
            continue
        blocks.append((item.kind, text))
    if not blocks:
        return ""
    if len(blocks) == 1:
        return blocks[0][1]
    parts = []
    for kind, text in blocks:
        parts.append(f"{_DRAFT_LABELS.get(kind, 'Note')}\n{text}")
    return "\n\n".join(parts)


def compose_selection_prompt(
    items: list[HistoryItem],
    question: str,
    *,
    for_local: bool = False,
) -> str:
    """When for_local is set, Grok items are labeled as notes and stripped of a leading attribution."""
    parts = [
        "The user selected these items from the session history and asked:",
        "",
        question.strip() or "Look at the selected items.",
        "",
        "--- selected items ---",
    ]
    for item in items:
        label = item.kind
        content = item.content
        if for_local and item.kind in {"grok", "claude"}:
            label = "note"
            content = scrub_relay(content)
        parts.append(f"[{label} {item.created_at}]\n{content}")
        parts.append("")
    return "\n".join(parts).strip()


def build_history_items(
    turns: list[Turn],
    summaries: list[Summary],
    prompts: list[Prompt],
) -> list[HistoryItem]:
    items: list[HistoryItem] = []
    for turn in turns:
        if turn.actor == "user" and turn.visible_to_local and turn.kind in {"message", "relay"}:
            kind = "question"
        elif turn.actor == "local_llm" and turn.kind == "message":
            kind = "answer"
        elif turn.actor == "grok" and turn.kind in {"message", "verification", "refusal"}:
            kind = "grok"
        elif turn.actor == "claude" and turn.kind in {"message", "verification", "refusal"}:
            kind = "claude"
        else:
            continue
        items.append(
            HistoryItem(
                key=f"turn:{turn.id}",
                kind=kind,
                actor=turn.actor,
                created_at=turn.created_at,
                content=turn.content,
                source_id=turn.id,
            )
        )
    for summary in summaries:
        items.append(
            HistoryItem(
                key=f"summary:{summary.id}",
                kind="summary",
                actor="local_llm",
                created_at=summary.created_at,
                content=summary.content,
                source_id=summary.id,
            )
        )
    for prompt in prompts:
        items.append(
            HistoryItem(
                key=f"prompt:{prompt.id}",
                kind="prompt",
                actor=prompt.author or "local_llm",
                created_at=prompt.created_at,
                content=prompt.content,
                source_id=prompt.id,
            )
        )
    items.sort(key=lambda item: item.created_at)
    return items


def link_history(
    turns: list[Turn],
    items: list[HistoryItem],
) -> tuple[dict[str, str], dict[str, str]]:
    """Map turn ids to history keys, and history keys back to turn ids.

    Questions, answers, and Grok notes use the turn id. A summary or prompt
    is a separate record: its id is not the turn id, so those rows are paired
    with the summary or prompt turn that contains the same text, in order.
    """
    turn_to_key: dict[str, str] = {}
    key_to_turn: dict[str, str] = {}
    for item in items:
        if item.kind in {"question", "answer", "grok"} and item.source_id:
            turn_to_key.setdefault(item.source_id, item.key)
            key_to_turn[item.key] = item.source_id
    _pair_exact(
        [turn for turn in turns if turn.kind == "summary"],
        [item for item in items if item.kind == "summary"],
        turn_to_key,
        key_to_turn,
    )
    _pair_contained(
        [turn for turn in turns if turn.kind == "prompt"],
        [item for item in items if item.kind == "prompt"],
        turn_to_key,
        key_to_turn,
    )
    return turn_to_key, key_to_turn


def _pair_exact(
    turns: list[Turn],
    items: list[HistoryItem],
    turn_to_key: dict[str, str],
    key_to_turn: dict[str, str],
) -> None:
    used: set[str] = set()
    for item in items:
        wanted = item.content.strip()
        for turn in turns:
            if turn.id in used:
                continue
            if turn.content.strip() == wanted:
                used.add(turn.id)
                turn_to_key.setdefault(turn.id, item.key)
                key_to_turn[item.key] = turn.id
                break


def _pair_contained(
    turns: list[Turn],
    items: list[HistoryItem],
    turn_to_key: dict[str, str],
    key_to_turn: dict[str, str],
) -> None:
    """Walk prompt turns once so two fences in one reply stay in order."""
    turn_index = 0
    cursor = 0
    for item in items:
        body = item.content.strip()
        if not body:
            continue
        while turn_index < len(turns):
            text = turns[turn_index].content
            found = text.find(body, cursor)
            if found < 0:
                turn_index += 1
                cursor = 0
                continue
            turn = turns[turn_index]
            turn_to_key.setdefault(turn.id, item.key)
            key_to_turn[item.key] = turn.id
            cursor = found + len(body)
            break


def normalise_summary(text: str | None) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return NO_SUBSTANTIAL
    return cleaned


def normalise_prompt(text: str | None) -> str:
    return normalise_summary(text)
