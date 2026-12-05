"""Agents, routes between them, and the migration from the two-model schema."""

import sqlite3

from monitor_maid.agents import default_handle, legacy_agent, valid_handle
from monitor_maid.context import build_local_messages
from monitor_maid.db import Database
from monitor_maid.agents import Agent
from monitor_maid.instructions import has_open_route, parse_instructions, parse_routes, strip_fences
from monitor_maid.policy import ROUTE_HARD_CAP, plan_route, route_final


def _session(db):
    return db.create_session(
        title="New session",
        execution_mode="manual",
        auto_limit=4,
        route_mode="auto_n",
        route_limit=4,
        monitor_mode=False,
        ollama_model="llama3.2",
    )


def test_handles():
    assert default_handle("ollama") == "local"
    assert default_handle("ollama", {"local"}) == "local2"
    assert default_handle("claude", {"claude", "claude2"}) == "claude3"
    assert valid_handle("local2")
    assert not valid_handle("Local")
    assert not valid_handle("2local")
    assert legacy_agent("grok", False, {}) == "grok"
    assert legacy_agent("user", False, {"channel": "claude"}) == "claude"
    assert legacy_agent("user", True, {}) == "local"
    assert legacy_agent("system", False, {}) == ""


def test_parse_routes():
    text = (
        "Plan.\n"
        "```maid-to:local\nRead README.md and list the headings.\n```\n"
        "```maid-to-local\nOld spelling.\n```\n"
        "```maid-to:claude noreply\nGrok: review this.\n```\n"
        "```maid-to:local\nnever closed"
    )
    routes = parse_routes(text)
    assert [(r.target, r.text, r.reply) for r in routes] == [
        ("local", "Read README.md and list the headings.", True),
        ("local", "Old spelling.", True),
        ("claude", "review this.", False),
    ]
    assert has_open_route(text)
    assert not has_open_route("```maid-to:local\nclosed\n```")
    assert strip_fences(text).startswith("Plan.")


def test_coding_agents_shell_examples_are_not_requests():
    text = "Run this yourself:\n```bash\nrm build\n```\n"
    assert len(parse_instructions(text)) == 1
    assert parse_instructions(text, explicit_only=True) == []
    explicit = text + '```maid-exec\n{"op":"shell","command":"ls"}\n```\n'
    found = parse_instructions(explicit, explicit_only=True)
    assert [item.command for item in found] == ["ls"]


def test_route_plan():
    assert plan_route("manual", 0, 4) == "ask"
    assert plan_route("auto_n", 3, 4) == "auto"
    assert plan_route("auto_n", 4, 4) == "ask"
    assert plan_route("automatic", ROUTE_HARD_CAP - 1, 0) == "auto"
    assert plan_route("automatic", ROUTE_HARD_CAP, 0) == "stop"
    assert route_final("auto_n", 4, 4)
    assert not route_final("auto_n", 3, 4)
    assert not route_final("manual", 99, 4)


def test_new_session_has_a_local_agent_and_each_agent_has_its_own_context(tmp_path):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    session = _session(db)
    assert [a.handle for a in db.list_agents(session.id)] == ["local"]
    db.save_agent(Agent(session_id=session.id, handle="local2", backend="ollama", model="qwen"))
    db.save_agent(Agent(session_id=session.id, handle="claude", backend="claude", model="haiku"))
    db.add_turn(session.id, actor="user", kind="message", content="to-local", agent="local")
    db.add_turn(session.id, actor="user", kind="message", content="to-local2", agent="local2")
    db.add_turn(session.id, actor="user", kind="message", content="to-claude", agent="claude")
    db.add_turn(session.id, actor="claude", kind="message", content="claude-says", agent="claude")
    turns = db.list_turns(session.id)
    assert [t.visible_to_local for t in turns] == [True, True, False, False]

    def seen(handle):
        return [m["content"] for m in build_local_messages(turns, agent=handle)[1:]]

    assert seen("local") == ["to-local"]
    assert seen("local2") == ["to-local2"]
    db.close()


def test_save_agent_keeps_created_at_and_updates_session(tmp_path):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    session = _session(db)
    first = db.save_agent(Agent(session_id=session.id, handle="grok", backend="grok"))
    second = db.save_agent(
        Agent(session_id=session.id, handle="grok", backend="grok", external_id="abc")
    )
    assert second.created_at == first.created_at
    assert second.external_id == "abc"
    assert db.delete_session(session.id)
    assert db.list_agents(session.id) == []
    db.close()


def test_migrates_a_two_model_database(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO settings VALUES ('schema_version', '1');
        INSERT INTO settings VALUES ('default_grok_relay_mode', 'manual');
        INSERT INTO settings VALUES ('default_grok_relay_limit', '6');
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, closed_at TEXT, status TEXT NOT NULL,
            execution_mode TEXT NOT NULL, auto_limit INTEGER NOT NULL DEFAULT 4,
            auto_used INTEGER NOT NULL DEFAULT 0, grok_relay_mode TEXT NOT NULL,
            grok_relay_limit INTEGER NOT NULL DEFAULT 4,
            grok_relay_used INTEGER NOT NULL DEFAULT 0,
            monitor_mode INTEGER NOT NULL DEFAULT 0, ollama_model TEXT,
            cwd TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO sessions VALUES ('s1', 'Old', '2026-01-01', '2026-01-01', NULL, 'open',
            'manual', 4, 0, 'manual', 5, 1, 0, 'llama3.2', '/tmp');
        CREATE TABLE turns (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, seq INTEGER NOT NULL,
            actor TEXT NOT NULL, kind TEXT NOT NULL, content TEXT NOT NULL,
            created_at TEXT NOT NULL, visible_to_local INTEGER NOT NULL DEFAULT 1,
            metadata_json TEXT NOT NULL DEFAULT '{}', UNIQUE(session_id, seq)
        );
        INSERT INTO turns VALUES ('t1', 's1', 1, 'user', 'message', 'hi local', 'x', 1, '{}');
        INSERT INTO turns VALUES ('t2', 's1', 2, 'local_llm', 'message', 'hello', 'x', 1, '{}');
        INSERT INTO turns VALUES ('t3', 's1', 3, 'user', 'message', 'hi grok', 'x', 0,
            '{"channel": "grok"}');
        INSERT INTO turns VALUES ('t4', 's1', 4, 'grok', 'message', 'grok here', 'x', 0, '{}');
        INSERT INTO turns VALUES ('t5', 's1', 5, 'system', 'error', 'oops', 'x', 0, '{}');
        """
    )
    conn.commit()
    conn.close()

    db = Database(path)
    db.migrate()
    db.migrate()
    session = db.get_session("s1")
    assert (session.route_mode, session.route_limit, session.route_used) == ("manual", 5, 1)
    assert [t.agent for t in db.list_turns("s1")] == ["local", "local", "grok", "grok", ""]
    agents = {a.handle: a for a in db.list_agents("s1")}
    assert agents["local"].model == "llama3.2"
    assert agents["grok"].backend == "grok"
    from monitor_maid.config import Settings

    settings = Settings.load(db)
    assert settings.default_route_mode == "manual"
    assert settings.default_route_limit == 6
    db.close()


def test_backfill_fills_model_and_cli_session_once(tmp_path):
    db = Database(tmp_path / "maid.db")
    db.migrate()
    session = _session(db)
    db.save_agent(Agent(session_id=session.id, handle="claude", backend="claude"))
    db.save_agent(Agent(session_id=session.id, handle="grok", backend="grok"))
    db.add_turn(session.id, actor="user", kind="message", content="hi",
                metadata={"channel": "claude", "model": "opus"}, agent="claude")
    db.add_turn(session.id, actor="system", kind="message",
                content="Claude · opus session: 11111111-aaaa", agent="local")
    db.add_turn(session.id, actor="system", kind="message",
                content="Claude session: 22222222-bbbb", agent="local")
    db.add_turn(session.id, actor="system", kind="message",
                content="Grok Build session: 33333333-cccc", agent="local")
    db.set_setting("agents_backfilled", "0")
    db.migrate()
    claude = db.get_agent(session.id, "claude")
    assert (claude.model, claude.external_id) == ("opus", "22222222-bbbb")
    assert db.get_agent(session.id, "grok").external_id == "33333333-cccc"
    # Ended later: the next start does not bring the old session back.
    claude.external_id = ""
    db.save_agent(claude)
    db.migrate()
    assert db.get_agent(session.id, "claude").external_id == ""
    db.close()
