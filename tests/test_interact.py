"""Interact with Local sends tasks one way and command results back."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6")

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from monitor_maid.context import build_local_messages
from monitor_maid.db import Database
from monitor_maid.grok_build import RunResult
from monitor_maid.models import LLMReply
from monitor_maid.ollama_client import OllamaClient
from monitor_maid.prompts import INTERACT_ASK
from monitor_maid.ui.dialogs import LocalSessionDialog
from monitor_maid.ui.main_window import MainWindow


@pytest.fixture
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def _close(window, db, qapp) -> None:
    for session in db.list_sessions():
        if session.status != "closed":
            db.mark_closed(session.id)
    window.close()
    for _ in range(40):
        qapp.processEvents()
        if window._quit_done and not window.isVisible():
            break


def _wait_idle(window, qapp) -> None:
    for _ in range(400):
        qapp.processEvents()
        if not window.orchestrator.busy and not window.orchestrator.queue:
            return
        QTest.qWait(50)
    raise AssertionError(window.status_label.text())


def test_launch_has_no_session_and_interact_needs_one(tmp_path, qapp):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    window.show()
    qapp.processEvents()
    assert window.orchestrator.current() is None
    assert window.orchestrator.submit_interact() is False
    assert "Open a local session" in window.status_label.text()
    _close(window, db, qapp)
    db.close()


def test_local_session_dialog_requires_a_real_folder(tmp_path, qapp):
    dialog = LocalSessionDialog(["llama3.2"], "llama3.2", str(tmp_path))
    dialog.folder.setText(str(tmp_path / "missing-folder"))
    dialog.start_button.click()
    assert dialog.choice_folder == ""
    dialog.folder.setText(str(tmp_path))
    dialog.start_button.click()
    assert dialog.choice_model == "llama3.2"
    assert dialog.choice_folder == str(tmp_path.resolve())


def _grok_run(prompts: list[str], replies: list[str]):
    def fake_run(spec, on_update=None, *, binary=None):
        prompts.append(spec.prompt)
        text = replies[min(len(prompts), len(replies)) - 1]
        return RunResult(
            exit_code=0,
            session_id="11111111-1111-4111-8111-111111111111",
            text=text,
            display=text,
            stderr="",
            refused=False,
        )

    return fake_run


def _open(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr("monitor_maid.orchestrator.grok_available", lambda: True)
    db = Database(tmp_path / "maid.db")
    db.migrate()
    window = MainWindow(db)
    window.show()
    qapp.processEvents()
    window.orchestrator.new_session(cwd=str(tmp_path))
    qapp.processEvents()
    window.orchestrator.ensure_agent("grok", "grok", "grok-test")

    def no_dialog(request, on_done):
        raise AssertionError(f"unexpected hand-off dialog: {request}")

    window.hooks.open_forward = no_dialog
    return db, window


def test_delegate_runs_the_task_feeds_results_back_and_returns_the_outcome(
    tmp_path, qapp, monkeypatch
):
    prompts: list[str] = []
    local_calls: list[list[dict]] = []
    monkeypatch.setattr(
        "monitor_maid.orchestrator.run_prompt",
        _grok_run(
            prompts,
            [
                "```maid-to-local\nPrint hello-from-local with the shell.\n```",
                "```maid-to:local\nDo it again.\n```",
            ],
        ),
    )

    def fake_chat(self, model, messages, timeout):
        local_calls.append(messages)
        if len(local_calls) == 1:
            return LLMReply(
                text=(
                    "running it\n"
                    "```maid-exec\n"
                    '{"op":"shell","command":"echo hello-from-local"}\n'
                    "```"
                )
            )
        return LLMReply(text="done-local: it printed hello")

    monkeypatch.setattr(OllamaClient, "chat", fake_chat)
    db, window = _open(tmp_path, qapp, monkeypatch)
    session = window.orchestrator.current()
    assert session.cwd == str(tmp_path)
    db.add_turn(session.id, actor="user", kind="message", content="secret-local-fact")
    window.orchestrator.set_execution_mode("automatic", 4)
    # Three hand-offs: the task to local, host results back to local, and the
    # outcome back to Grok.
    window.orchestrator.set_route_mode("auto_n", 3)

    assert window.orchestrator.submit_interact()
    _wait_idle(window, qapp)

    assert len(prompts) == 2, window.status_label.text()
    assert prompts[0].endswith(INTERACT_ASK)
    assert "You are @grok" in prompts[0]
    assert "@local" in prompts[0]
    assert "You are @grok" not in prompts[1]
    assert all("secret-local-fact" not in prompt for prompt in prompts)
    # Local saw its command output and finished the task.
    assert len(local_calls) == 2
    assert "hello-from-local" in local_calls[1][-1]["content"]
    # Grok got local's reply and the host report, and was told to stop.
    assert "done-local" in prompts[1]
    assert "hello-from-local" in prompts[1]
    assert "exit code: 0" in prompts[1]
    assert "budget for this message is used up" in prompts[1]
    # Grok's second task was not followed after the budget ran out.
    assert window.orchestrator.current().route_used == 3
    local = "\n".join(
        message["content"] for message in build_local_messages(db.list_turns(session.id))
    )
    assert "secret-local-fact" in local
    assert "Print hello-from-local with the shell." in local
    assert "Do it again." not in local
    assert "Delegate to @local" not in local
    _close(window, db, qapp)
    db.close()


def test_declining_a_hand_off_stops_the_chain(tmp_path, qapp, monkeypatch):
    prompts: list[str] = []
    monkeypatch.setattr(
        "monitor_maid.orchestrator.run_prompt",
        _grok_run(prompts, ["```maid-to:local\nList the files.\n```"]),
    )

    def fail_chat(*_args, **_kwargs):
        raise AssertionError("local was called after the hand-off was declined")

    monkeypatch.setattr(OllamaClient, "chat", fail_chat)
    db, window = _open(tmp_path, qapp, monkeypatch)
    window.orchestrator.set_route_mode("manual", 4)
    asked = []

    def decline(request, on_done):
        asked.append((request.source, request.target, request.kind))
        on_done(False)

    window.hooks.open_forward = decline
    assert window.orchestrator.send("grok", "Have local list the files.")
    _wait_idle(window, qapp)
    assert asked == [("grok", "local", "route")]
    assert len(prompts) == 1
    assert "was not sent" in window.status_label.text()
    _close(window, db, qapp)
    db.close()


def test_unknown_handle_is_reported_and_not_sent(tmp_path, qapp, monkeypatch):
    prompts: list[str] = []
    monkeypatch.setattr(
        "monitor_maid.orchestrator.run_prompt",
        _grok_run(prompts, ["```maid-to:nobody\nHello.\n```"]),
    )
    db, window = _open(tmp_path, qapp, monkeypatch)
    assert window.orchestrator.send("grok", "hi")
    _wait_idle(window, qapp)
    turns = db.list_turns(window.orchestrator.current().id)
    assert any("@nobody, which is not in this session" in t.content for t in turns)
    _close(window, db, qapp)
    db.close()


def test_delegate_limit_zero_does_not_call_grok(tmp_path, qapp, monkeypatch):
    def fail_run(*_args, **_kwargs):
        raise AssertionError("Grok was called even though the hop limit is 0")

    monkeypatch.setattr("monitor_maid.orchestrator.run_prompt", fail_run)
    db, window = _open(tmp_path, qapp, monkeypatch)
    window.orchestrator.set_route_mode("auto_n", 0)
    assert window.orchestrator.submit_interact() is False
    assert "limit is 0" in window.status_label.text()
    _close(window, db, qapp)
    db.close()


def test_claude_command_request_runs_and_the_result_goes_back(tmp_path, qapp, monkeypatch):
    prompts: list[str] = []
    replies = [
        "I can't run that here.\n"
        "```bash\necho example-only\n```\n"
        '```maid-exec\n{"op":"shell","command":"echo from-host"}\n```',
        "All done.",
    ]
    monkeypatch.setattr(
        "monitor_maid.orchestrator.run_claude_prompt", _grok_run(prompts, replies)
    )
    db, window = _open(tmp_path, qapp, monkeypatch)
    window.orchestrator.ensure_agent("claude", "claude", "haiku")
    window.orchestrator.set_execution_mode("automatic", 4)
    window.orchestrator.set_route_mode("auto_n", 4)
    assert window.orchestrator.send("claude", "Run echo from-host for me.")
    _wait_idle(window, qapp)

    assert len(prompts) == 2
    assert "You are @claude" in prompts[0]
    assert prompts[0].endswith("Run echo from-host for me.")
    assert "The app ran the host commands" in prompts[1]
    assert "from-host" in prompts[1]
    commands = db.list_commands(window.orchestrator.current().id)
    # The bash example was not treated as a request.
    assert [c.command for c in commands] == ["echo from-host"]
    assert window.orchestrator.agent("claude").external_id
    assert window.orchestrator.current().route_used == 1
    _close(window, db, qapp)
    db.close()


def test_reopening_a_session_puts_its_agents_back_in_the_boxes(tmp_path, qapp, monkeypatch):
    db, window = _open(tmp_path, qapp, monkeypatch)
    orch = window.orchestrator
    first = orch.current()
    orch.ensure_agent("local", "ollama", "llama3.2")
    orch.ensure_agent("claude", "claude", "haiku", external_id="claude-abc")
    db.add_turn(first.id, actor="user", kind="message", content="hi local", agent="local")
    db.add_turn(first.id, actor="claude", kind="message", content="hi", agent="claude")
    # @grok was set up by _open but never used, so it does not take a box.

    orch.new_session(cwd=str(tmp_path))
    qapp.processEvents()
    # A new session has no used agents, so the boxes are left alone.
    assert all(not lane.binding.handle for lane in window.composer.lanes)

    orch.select_session(first.id)
    qapp.processEvents()
    lanes = window.composer.lanes
    assert len(lanes) >= 2
    assert (lanes[0].binding.handle, lanes[0].model_key()) == ("local", "ollama:llama3.2")
    assert lanes[0].handle_label.text() == "@local"
    claude = lanes[1].binding
    assert (claude.handle, claude.model_key, claude.session_id, claude.bound) == (
        "claude", "claude:haiku", "claude-abc", True
    )
    assert lanes[1].model_key() == "claude:haiku"

    # The next message from the second box resumes the same Claude session.
    specs = []

    def fake_claude(spec, on_update=None):
        specs.append(spec)
        return RunResult(0, "claude-abc", "back", "back", "")

    monkeypatch.setattr("monitor_maid.orchestrator.run_claude_prompt", fake_claude)
    lanes[1].edit.setPlainText("continue")
    window.composer._send_lane(lanes[1])
    _wait_idle(window, qapp)
    assert specs and specs[0].resume_id == "claude-abc"
    assert [a.handle for a in db.list_agents(first.id)].count("claude") == 1
    _close(window, db, qapp)


def _reject_all(window) -> None:
    from monitor_maid.models import ApprovalResult

    window.hooks.open_approval = lambda request, on_done: on_done(ApprovalResult("reject"))


def test_rejected_claude_command_is_reported_back(tmp_path, qapp, monkeypatch):
    prompts: list[str] = []
    replies = [
        '```maid-exec\n{"op":"shell","command":"echo nope"}\n```',
        "Understood, I will not run it.",
    ]
    monkeypatch.setattr(
        "monitor_maid.orchestrator.run_claude_prompt", _grok_run(prompts, replies)
    )
    db, window = _open(tmp_path, qapp, monkeypatch)
    window.orchestrator.ensure_agent("claude", "claude", "haiku")
    window.orchestrator.set_execution_mode("manual", 0)
    window.orchestrator.set_route_mode("auto_n", 4)
    _reject_all(window)
    assert window.orchestrator.send("claude", "Run echo nope.")
    _wait_idle(window, qapp)

    assert len(prompts) == 2, window.status_label.text()
    assert "status: rejected" in prompts[1]
    assert "not run: echo nope" in prompts[1]
    assert "Rejected by the user." in prompts[1]
    assert "were not run" in prompts[1]
    assert window.orchestrator.current().route_used == 1
    _close(window, db, qapp)
    db.close()


def test_rejected_local_command_reaches_local_and_then_the_sender(
    tmp_path, qapp, monkeypatch
):
    prompts: list[str] = []
    local_calls: list[list[dict]] = []
    monkeypatch.setattr(
        "monitor_maid.orchestrator.run_prompt",
        _grok_run(prompts, ["```maid-to:local\nRun echo nope.\n```", "ok"]),
    )

    def fake_chat(self, model, messages, timeout):
        local_calls.append(messages)
        if len(local_calls) == 1:
            return LLMReply(text='```maid-exec\n{"op":"shell","command":"echo nope"}\n```')
        return LLMReply(text="The command was rejected, so I could not run it.")

    monkeypatch.setattr(OllamaClient, "chat", fake_chat)
    db, window = _open(tmp_path, qapp, monkeypatch)
    window.orchestrator.set_execution_mode("manual", 0)
    window.orchestrator.set_route_mode("auto_n", 4)
    _reject_all(window)
    assert window.orchestrator.send("grok", "Get local to echo nope.")
    _wait_idle(window, qapp)

    # Local was told its command was rejected, and answered from that.
    assert len(local_calls) == 2, window.status_label.text()
    assert "Rejected by the user." in local_calls[1][-1]["content"]
    # Grok got local's real answer and the report, not an empty turn.
    assert len(prompts) == 2
    assert "could not run it" in prompts[1]
    assert "status: rejected" in prompts[1]
    _close(window, db, qapp)
    db.close()
