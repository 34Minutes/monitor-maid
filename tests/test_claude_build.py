"""Headless Claude command shape, stream-json parsing, and on-disk sessions."""

import json
from pathlib import Path

import pytest

from monitor_maid.claude_build import (
    ClaudeBuildError,
    RunSpec,
    build_command,
    delete_session,
    export_session,
    format_events,
    list_sessions,
    parse_stdout_line,
    project_dir,
)


def test_build_command_is_headless_and_names_the_model():
    spec = RunSpec(
        cwd="/tmp",
        prompt="Where is the runner?",
        model="sonnet",
        new_session_id="33333333-3333-4333-8333-333333333333",
    )
    command = build_command(spec, "claude")
    assert command[:2] == ["claude", "-p"]
    assert "Where is the runner?" in command
    assert command[command.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in command
    assert command[command.index("--model") + 1] == "sonnet"
    assert command[command.index("--session-id") + 1] == spec.new_session_id
    assert "--permission-mode" in command
    assert "--dangerously-skip-permissions" not in command


def test_resume_and_skip_permissions_are_explicit():
    spec = RunSpec(
        cwd="/tmp",
        prompt="continue",
        resume_id="11111111-1111-4111-8111-111111111111",
        always_approve=True,
    )
    command = build_command(spec, "claude")
    assert command[command.index("--resume") + 1] == spec.resume_id
    assert "--session-id" not in command
    assert "--dangerously-skip-permissions" in command
    assert "--permission-mode" not in command


def test_resume_and_new_id_cannot_both_be_set():
    spec = RunSpec(cwd="/tmp", prompt="x", resume_id="a", new_session_id="b")
    with pytest.raises(ClaudeBuildError):
        build_command(spec, "claude")


def test_stream_json_keeps_assistant_text_and_session_id():
    session = "22222222-2222-4222-8222-222222222222"
    init = parse_stdout_line(json.dumps({"type": "system", "subtype": "init", "session_id": session}))
    text = parse_stdout_line(
        json.dumps(
            {
                "type": "assistant",
                "session_id": session,
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Hello"}]},
            }
        )
    )
    tool = parse_stdout_line(
        json.dumps(
            {
                "type": "assistant",
                "session_id": session,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "name": "Bash", "input": {}}],
                },
            }
        )
    )
    result = parse_stdout_line(
        json.dumps({"type": "result", "session_id": session, "result": "Hello", "is_error": False})
    )
    assert init is not None and init.session_id == session
    assert text is not None and text.text == "Hello"
    assert tool is not None and "Bash" in tool.text
    display, answer = format_events([event for event in (init, text, tool, result) if event])
    assert answer == "Hello"
    assert "Bash" in display
    assert "Hello" in display


def test_list_export_and_delete_use_the_project_folder(tmp_path: Path):
    cwd = tmp_path / "work"
    cwd.mkdir()
    root = tmp_path / "projects"
    folder = project_dir(str(cwd), root=root)
    folder.mkdir(parents=True)
    session = "44444444-4444-4444-8444-444444444444"
    transcript = folder / f"{session}.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps({"type": "summary", "summary": "Fix the runner"}),
                json.dumps(
                    {
                        "type": "user",
                        "message": {"role": "user", "content": "Look at the runner."},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "It lives in orchestrator.py."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    listed = list_sessions(str(cwd), root=root)
    assert [item.session_id for item in listed] == [session]
    assert listed[0].summary == "Fix the runner"
    target = tmp_path / "out.md"
    export_session(session, target, cwd=str(cwd), root=root)
    exported = target.read_text(encoding="utf-8")
    assert "Look at the runner." in exported
    assert "orchestrator.py" in exported
    delete_session(session, cwd=str(cwd), root=root)
    assert list_sessions(str(cwd), root=root) == []
    with pytest.raises(ClaudeBuildError):
        export_session(session, tmp_path / "again.md", cwd=str(cwd), root=root)
