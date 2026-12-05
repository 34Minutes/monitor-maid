from monitor_maid.context import (
    build_grok_input,
    build_history_items,
    build_local_messages,
    compose_selection_prompt,
    format_transcript,
    normalise_prompt,
    seed_draft,
    shutdown_plan,
    summary_messages,
)
from monitor_maid.models import NO_SUBSTANTIAL, HistoryItem, Prompt, Summary, Turn, display_actor


def _turn(**kwargs) -> Turn:
    base = dict(
        id="t",
        session_id="s",
        seq=1,
        actor="user",
        kind="message",
        content="hello",
        created_at="2026-11-08T00:00:00+00:00",
        visible_to_local=True,
        metadata={},
    )
    base.update(kwargs)
    return Turn(**base)


def test_local_messages_drop_grok_even_if_marked_visible():
    turns = [
        _turn(id="1", seq=1, actor="user", content="What is 2+2?"),
        _turn(id="2", seq=2, actor="local_llm", content="4"),
        _turn(
            id="3",
            seq=3,
            actor="grok",
            content="GROK_SECRET_PHRASE says the answer is wrong",
            visible_to_local=True,
        ),
        _turn(
            id="4",
            seq=4,
            actor="user",
            content="hidden question",
            visible_to_local=False,
        ),
        _turn(id="5", seq=5, actor="system", kind="command_result", content="exit 0"),
    ]
    messages = build_local_messages(turns)
    blob = "\n".join(message["content"] for message in messages)
    assert "GROK_SECRET_PHRASE" not in blob
    assert "hidden question" not in blob
    assert "What is 2+2?" in blob
    assert "[host]\nexit 0" in blob
    assert messages[0]["role"] == "system"


def test_grok_sees_local_transcript_as_quoted_text():
    turns = [
        _turn(id="1", seq=1, actor="user", content="local question"),
        _turn(id="2", seq=2, actor="local_llm", content="local answer"),
        _turn(id="3", seq=3, actor="user", content="ask grok", visible_to_local=False),
        _turn(id="4", seq=4, actor="grok", content="grok answer", visible_to_local=False),
    ]
    payload = build_grok_input(turns, budget=8000)
    roles = [item["role"] for item in payload]
    assert roles[0] == "system"
    transcript = payload[1]["content"]
    assert "local question" in transcript
    assert "local answer" in transcript
    assert "Local model" in transcript
    # The local answer must not be sent as Grok's own assistant turn.
    assistant = [item["content"] for item in payload if item["role"] == "assistant"]
    assert assistant == ["grok answer"]
    assert any(item["content"] == "ask grok" for item in payload)


def test_transcript_truncates_oldest_turns():
    turns = [
        _turn(id=str(i), seq=i, content="X" * 100, created_at=f"2026-11-08T00:00:{i:02d}+00:00")
        for i in range(20)
    ]
    text = format_transcript(turns, budget=400)
    assert "omitted" in text
    assert text.endswith("X" * 100) or "X" in text


def test_shutdown_plan_and_prompts():
    assert shutdown_plan([]) == "skip"
    short = [_turn(content="hi")]
    assert shutdown_plan(short) == "note"
    long_user = _turn(content="Please explain how the session summary should be stored " * 3)
    reply = _turn(id="2", seq=2, actor="local_llm", content="It goes in the summaries table.")
    assert shutdown_plan([long_user, reply]) == "ask"
    assert normalise_prompt("  Keep the carried summary.  ") == "Keep the carried summary."
    assert normalise_prompt("") == NO_SUBSTANTIAL
    assert normalise_prompt(None) == NO_SUBSTANTIAL
    assert display_actor("local_llm", "prompt", True) == "Prompt"
    assert display_actor("grok", "prompt", False) == "Prompt"
    assert display_actor("user", "message", True, {"seed": True, "source_kind": "conclusion"}) == (
        "Carried prompt"
    )


def test_history_items_and_local_selection_hides_grok_label():
    turns = [
        _turn(id="u", actor="user", content="question"),
        _turn(id="a", seq=2, actor="local_llm", content="answer"),
        _turn(id="g", seq=3, actor="grok", kind="message", content="Grok: a note", visible_to_local=False),
    ]
    items = build_history_items(
        turns,
        [Summary(id="s", session_id="s", content="sum", created_at="2026-11-08T00:01:00+00:00")],
        [Prompt(id="c", session_id="s", content="done", created_at="2026-11-08T00:02:00+00:00", author="grok")],
    )
    kinds = [item.kind for item in items]
    assert kinds == ["question", "answer", "grok", "summary", "prompt"]
    assert items[-1].actor == "grok"
    prompt = compose_selection_prompt(
        [HistoryItem("k", "grok", "grok", "t", "Grok: check the logs", "g")],
        "Look at this",
        for_local=True,
    )
    assert "Grok:" not in prompt
    assert "[note " in prompt
    assert "check the logs" in prompt


def test_seed_draft_is_editable_text_and_hides_grok_attribution():
    items = [
        HistoryItem("q", "question", "user", "t1", "What is in the home directory?", "q"),
        HistoryItem("a", "answer", "local_llm", "t2", "A listing was produced.", "a"),
        HistoryItem("s", "summary", "local_llm", "t3", "The user listed the home directory.", "s"),
        HistoryItem("c", "conclusion", "local_llm", "t4", "The listing was approved.", "c"),
        HistoryItem("p", "prompt", "grok", "t6", "Do the next step with manual approval.", "p"),
        HistoryItem("g", "grok", "grok", "t5", "Grok: look at the listing", "g"),
    ]
    draft = seed_draft(items)
    assert draft.index("Question") < draft.index("Answer") < draft.index("Summary")
    assert "What is in the home directory?" in draft
    assert "A listing was produced." in draft
    assert "The user listed the home directory." in draft
    assert draft.count("Prompt\n") == 2
    assert "Note\nlook at the listing" in draft
    assert "Grok:" not in draft
    assert seed_draft([HistoryItem("p", "prompt", "local_llm", "t", "Keep going.", "p")]) == (
        "Keep going."
    )
    assert seed_draft(
        [HistoryItem("a", "answer", "local_llm", "t2", "Only the reply.", "a")]
    ) == "Only the reply."
    assert seed_draft([HistoryItem("g", "grok", "grok", "t", "Grok: check the logs", "g")]) == (
        "check the logs"
    )
    assert seed_draft([HistoryItem("g", "grok", "grok", "t", "   ", "g")]) == ""
    assert display_actor("user", "message", True, {"seed": True, "source_kind": "summary"}) == (
        "Carried summary"
    )


def test_summary_covers_every_agent():
    turns = [
        _turn(id="1", seq=1, actor="user", agent="claude",
              content="Refactor the orchestrator into agents and steps, please."),
        _turn(id="2", seq=2, actor="claude", agent="claude", visible_to_local=False,
              content="CLAUDE_WORK: split jobs into steps."),
        _turn(id="3", seq=3, actor="user", kind="relay", agent="local",
              content="Read notes.md", metadata={"from": "claude"}),
        _turn(id="4", seq=4, actor="system", kind="command_result", agent="local",
              content="Command approved.\nstdout:\n" + "Y" * 5000),
        _turn(id="5", seq=5, actor="local_llm", agent="local", content="LOCAL_SUMMARY"),
        _turn(id="6", seq=6, actor="system", kind="error", content="IGNORED_NOTICE"),
    ]
    # Only Claude talked to the person, and that is still worth a summary.
    assert shutdown_plan(turns[:2]) == "ask"
    messages = summary_messages(turns)
    assert [m["role"] for m in messages] == ["system", "user"]
    body = messages[1]["content"]
    assert "[User to @claude]" in body and "CLAUDE_WORK" in body
    assert "[@claude to @local]" in body
    assert "[Host, for @local]" in body and "Y" * 5000 not in body
    assert "[@local]\nLOCAL_SUMMARY" in body
    assert "IGNORED_NOTICE" not in body
    assert body.rstrip().endswith("No substantial discussion.\nReply with the summary only, without a title.")


def test_fit_messages_keeps_the_system_prompt_and_the_newest_turns():
    from monitor_maid.context import TRIM_NOTE, fit_messages

    system = {"role": "system", "content": "SYSTEM"}
    chat = [system]
    for i in range(40):
        chat.append({"role": "user", "content": f"q{i} " + "x" * 300})
        chat.append({"role": "assistant", "content": f"a{i} " + "y" * 300})
    chat.append({"role": "user", "content": "LAST"})

    same, note = fit_messages(chat[:3], 4096)
    assert same == chat[:3] and note == ""

    fitted, note = fit_messages(chat, 4096)
    assert fitted[0]["content"] == "SYSTEM\n\n" + TRIM_NOTE
    assert fitted[-1]["content"] == "LAST"
    assert fitted[1]["role"] == "user"
    assert sum(len(m["content"]) for m in fitted) // 3 < 4096 - 1024
    assert note.startswith("Left out ") and "4096-token" in note
    kept = fitted[1:]
    assert kept == chat[len(chat) - len(kept):]


def test_fit_messages_keeps_the_end_of_one_long_message():
    from monitor_maid.context import fit_messages

    big = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "START " + "z" * 20000 + " INSTRUCTION"},
    ]
    fitted, note = fit_messages(big, 2048)
    body = fitted[1]["content"]
    assert body.endswith(" INSTRUCTION") and "START" not in body
    assert body.startswith("…(the start of this message was cut")
    assert note == "Cut the start of the newest message to fit a 2048-token context."
