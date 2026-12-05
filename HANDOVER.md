# Handover: Monitor Maid

Notes for picking this work up in a new session. Updated 2026-12-05.

## The goal

One desktop app that connects several LLMs (local Ollama models, Claude Code, Grok Build, Gemini CLI), keeps
every turn in a local SQLite database, and lets them work together. The chat is on the left; history,
commands and the input boxes are on the right. One box per model.

The main reason it exists is cost. The user cannot afford the larger plans, so the online models
should hand work that a local model can do (reading and summarising files, searching, running
commands and reporting output) to the free local model, and only spend paid tokens on judgement.

Models that cannot run commands themselves ask the app to, with a `maid-exec` fence. The app applies
its safety policy (denylist, approval modes), runs the command, and sends the result back to the
model that asked. A model can hand a task to another model with a `maid-to:<handle>` fence.

The user prefers to stay in Python with PyQt6.

## Where things stand

Everything is on `main` and pushed to origin (`518d8f1`, 2026-12-05). The `agent-refactor`
branch was fast-forwarded into `main`; it is still there locally, never pushed, and can be deleted.
Work on `main` or a new branch from it.

`/Applications/Monitor Maid.app` was rebuilt from `518d8f1` with `scripts/build-deploy-local.sh`
(builds with PyInstaller, quits the app normally, replaces the bundle, smoke-tests it, and checks
that Application Support was not touched).

- `96bd726`: checkpoint of the earlier Claude Code work (per-box model registry, `claude_build.py`).
- `2e85679`: the agent refactor described below.
- Then: real-model fixes, whole-session summaries, the MCP server (Claude and Grok), Ollama
  `num_ctx` and chat trimming, restoring agents into boxes, reporting rejected and blocked
  commands back (`d8781e5`), and the Gemini CLI backend (`518d8f1`).

134 tests pass.

**Tested against real models on 2026-12-05** (Claude `haiku`, Ollama `hermes-4-14b`), driven
headlessly against a throwaway database. Both paths work end to end:

- Fences: Claude → `maid-to:local` → `read_file` → results → outcome back to Claude. 3 hops.
- MCP: Claude calls `delegate_to_local` within its own run. 2 hops, one Claude run.

That testing found and fixed:

- The outcome sent back to the delegating model carried up to 6,000 characters of each command's
  output, so Claude paid for the file anyway. Returns now use `_command_report(..., brief=True)`
  (300 characters per output).
- The local model answered (guessed) in the same reply that asked to read the file, and the guess
  stayed in its context as if the work were done. `instructions.cut_after_requests` now drops
  anything a local model writes after its last `maid-exec` fence.

## How the refactor works

- **Agents** (`monitor_maid/agents.py`, `agents` table). Each model in a wrapper session is an
  agent with a handle: `local`, `claude`, `grok`, then `local2`, `claude2` … The handle stays when
  the model behind it changes. Ollama agents are stateless: their chat is rebuilt from their own
  turns. Grok and Claude keep their history in their CLI session (`external_id`), so only the new
  message is sent.
- **Turns** have an `agent` column, the conversation they belong to. `visible_to_local` is still
  written for compatibility but context building uses `agent` (`context.is_local_context`).
- **Steps** (`models.Step`, orchestrator `_start_steps` … `_after_reply`). A job is a list of
  steps. Each step delivers to one agent, runs the `maid-exec` requests in the reply, then:
  1. if it asked for commands, sends the results back to the same agent (`results` step),
     including rejected and blocked ones (marked `not run:`), so the agent knows they did not run;
  2. otherwise follows closed `maid-to:` fences (`route` steps);
  3. otherwise returns the outcome to the sender (`return` step) using `reply_chain`, a stack of
     handles waiting for an outcome.
- **Hand-off budget** (`policy.plan_route`, `route_final`). Every route, results and return step
  is a hop and is gated by the session's route mode and limit. The count resets with each message
  the person sends. Fully automatic stops at `ROUTE_HARD_CAP = 25`.
- Grok and Claude get `prompts.routing_preamble` on their first message (lists the other agents
  and the fence syntax). Their generic ```` ```bash ```` fences are ignored
  (`parse_instructions(..., explicit_only=True)`); only `maid-exec` counts.
- Session columns `grok_relay_*` were renamed to `route_mode`, `route_limit`, `route_used`.
  Settings keys moved to `default_route_mode` and `default_route_limit`, falling back to the old keys.

## Summaries

`context.summary_messages` and `prompt_messages` now quote the whole session, every agent, labelled
by who wrote it (`session_transcript`), keeping the newest turns within `NOTE_BUDGET` (12,000
characters). Command output is clipped to 600 characters. `shutdown_plan` counts every agent's
turns, so a mostly-Claude session is summarised. The local model reads Claude's and Grok's text
only in that one-off call; summary turns are never part of its chat.

## MCP server (built 2026-12-05)

`monitor_maid/mcp_server.py`: the streamable HTTP transport of MCP with JSON responses, standard
library only (no `mcp` dependency for PyInstaller). Tools: `delegate_to_local(task, agent)`,
`run_on_host(op, ...)`, `list_agents()`, for Claude and Grok. Fences stay for models without tools.

- Started on the first Claude run (`Orchestrator._ensure_mcp`), on `127.0.0.1`, random port. Each
  Claude run gets its own bearer token naming its session and handle; it is revoked when the run
  ends. Set `MONITOR_MAID_NO_MCP=1` to turn it off for both.
- Claude runs get `--mcp-config <inline JSON>`, `--allowedTools mcp__maid__…` (comma-separated)
  and `MCP_TOOL_TIMEOUT` of 30 minutes. Checked against Claude Code 2.1.332; the docs site was
  unreachable, so this was confirmed by running it.
- Re-entrancy: `_run` keeps one callback slot per ticket. A tool call arrives on an HTTP thread,
  is passed to the GUI thread by a signal, and waits on a `_ToolSlot`. Tool calls run one at a
  time (`_tool_queue`). A call runs as a sub-chain of the current job (`_Nested`): the outer chain
  is set aside and restored by `_end_nested`. If the Claude run finishes first, its result is
  deferred until the tool call ends.
- Each call is a hop under the same budget (`_gate` takes an optional `run`). `run_on_host` is a
  `tool` hop, then the normal approval path. During a tool call, routes may only go to local models.
- The result is also stored as a `host_report` turn for the caller, which keeps it out of
  `_unseen_results`.
- Grok (1.0.92) gets the tools too. It has no per-run MCP flag; `GROK_CONFIG` does not take
  `mcp_servers` (and a settings cache can skip the overlay), and it ignores `.mcp.json` in this
  setup. What works: an agent file passed with `--agent`, whose frontmatter lists the server
  (`mcp_server.write_grok_agent`, a 0600 temp file deleted when the run ends). The `mcpServers`
  frontmatter must be a list (`- maid: {type, url, headers}`); a mapping is rejected. With no body,
  Grok keeps its prompt and tools, less its default agent's small extras (system prompt 970 vs 1,108
  tokens, tool definitions 9,039 vs 9,701, no workflows block). Grok's default tool timeout is
  6,000 s. Checked with real Grok: two `delegate_to_local` calls, then `list_agents` on resume.

## Gemini CLI (added 2026-12-05)

`monitor_maid/gemini_build.py`, backend `gemini`, handle `@gemini`, models `auto`, `pro`, `flash`,
`flash-lite` (`registry.GEMINI_MODELS`). Checked against Gemini CLI 0.72.0 (npm
`@google/gemini-cli`, installed at `/opt/homebrew/bin/gemini`).

- One process per turn: `gemini --skip-trust -p … --output-format stream-json --approval-mode
  auto_edit|yolo --allowed-mcp-server-names maid|none [--resume|--session-id] [--model]`.
  Without `--skip-trust` a headless run in an untrusted folder exits 55.
- Sign-in: a personal Google account is refused ("This client is no longer supported for Gemini
  Code Assist for individuals"). Only an API key works: `GEMINI_API_KEY` in `~/.zshrc`, read
  through the login-shell environment. The free tier's daily quota ran out on `flash` after two
  small runs; `flash-lite` kept working. A trivial prompt costs about 8–9k input tokens.
- The app's own Gemini home, `<data dir>/gemini-home` (`GEMINI_CLI_HOME`), so `~/.gemini` is left
  alone. Its settings.json (rewritten by `ensure_home`) copies the user's auth type (not
  `oauth-personal`) and names the maid server as `httpUrl: ${MAID_MCP_URL}` with a
  `Bearer ${MAID_MCP_TOKEN}` header, `trust: true`; Gemini expands `${VAR}` in settings. Each run
  passes the URL and its token in the environment. `GEMINI_CLI_SYSTEM_SETTINGS_PATH` cannot be used
  per run: Gemini skips it unless its folder is owned by root.
- stream-json: `init` (`session_id`), `message` (`role`, `content`, `delta`; the user prompt is
  echoed, skipped), `tool_use` (`tool_name`), `tool_result`, `error`, `result` (`status`,
  `error.message`). Stderr is retry traces and colour warnings, shown only on failure.
- Sessions: `<home>/.gemini/projects.json` maps the folder to a name; files are
  `<home>/.gemini/tmp/<name>/chats/session-*.jsonl`, first line `{"sessionId", "startTime"}`.
  Resume, export and delete in the box menu read these.
- MCP tool names appear as `mcp_maid_<tool>`; Gemini adds `wait_for_previous` to arguments and may
  call tools in parallel (the app queues them).
- Real run on 2026-12-05 (`flash-lite` + `hermes-4-14b`): Gemini called `delegate_to_local`, local
  read the file after approval, Gemini answered. 2 hops, one Gemini run.
- `models.SESSION_ACTORS`, `models.ACTOR_NAMES` and `agents.SESSION_BACKENDS` replace the old
  `{"grok", "claude"}` sets; add a new CLI backend there.

## Ollama context (`num_ctx`)

Setting `ollama_num_ctx` ("Ollama context (tokens)" in Settings), 0 = Automatic.
`OllamaClient.context_option` decides per model, once per URL and model: a number the person set
wins; else a model whose Modelfile sets `num_ctx` keeps it (both installed models,
`hermes-4-14b` and `arete-27b`, do); else the model's trained `context_length`, capped at
`AUTO_CONTEXT_CAP` (16,384). The same value is sent when a model is loaded (`start_model`),
because a different `num_ctx` makes Ollama reload the model.

Every Ollama chat goes through `orchestrator._local_chat`, which calls `context.fit_messages` with
`OllamaClient.context_size(model)` (the context actually in effect, Modelfile value included).
It keeps the system prompt and the newest whole messages within the context minus a reply reserve
(a quarter, at most 4,096 tokens), estimating 3 characters per token. It adds a line to the system
prompt saying earlier messages were left out. If the newest message alone is too long, it keeps its
end, where a summary's instruction is. The status bar reports what was left out.

What real Ollama 0.40.14 does without this, checked on 2026-12-05 with `num_ctx` 2048: a long
chat of many messages still works, because Ollama keeps the system prompt and drops old turns
itself, but it filled 1,991 of 2,048 tokens before the reply. A single message larger than the
context is refused with HTTP 400 ("exceeds the available context size"); trimmed, it is answered.
The tests stub `OllamaClient._show` in `tests/conftest.py`, so no test asks a real Ollama.

## Reopening a session

When the window switches to another session, `MainWindow._restore_lanes` puts the agents that
session used (any turns, or a CLI session to resume) back into the boxes, oldest first, adding
boxes up to `MAX_LANES` (3). Each box gets its handle, model, and the CLI session to resume. A new
session has no used agents, so the model just chosen in a box is left alone.
`Composer.set_models` prefers a box's bound model, so a later model list does not move it.
`list_agents` orders ties in `created_at` (stored to the second) by rowid, not by handle.

Agents made by the earlier migration had no model or CLI session id. `Database._backfill_agents`
fills them once (setting `agents_backfilled`) from each user turn's `model` metadata and from the
"Claude · opus session: <id>" notes written when a model session ended. On a copy of the real
database both sessions came back with `opus` and their Claude and Grok sessions.

## Known gaps

- No setting in the UI for the MCP tools; only the environment variable.
- A tool call longer than a few minutes (slow approvals) has not been tried against real Claude.
- "Create prompt with Grok" and command review still use `grok-build.json` (`_grok_config_spec`).
- `ui/main_window.py` is still about 1,900 lines.

## Working on this project

- Run tests with `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q`. macOS has no
  `timeout`, so to catch a hang wrap the command:
  `perl -e 'alarm 240; exec @ARGV' .venv/bin/python -m pytest -q`.
- A modal dialog (hand-off or approval) blocks a test forever. Window tests replace
  `window.hooks.open_forward` with a function that fails (see `tests/test_interact.py::_open`).
- The route to the receiver is itself a hop. A delegate round trip with command results uses
  three: task, results, return.
- Do not open the app against the real database to test a migration. Copy it first with
  `sqlite3` backup (the app may be running; it uses WAL) and point `MONITOR_MAID_DATA_DIR` at the
  copy. The real data is in `~/Library/Application Support/MonitorMaid/`.
- Model replies are faked by patching `monitor_maid.orchestrator.run_prompt` (Grok),
  `monitor_maid.orchestrator.run_claude_prompt` (Claude) and `OllamaClient.chat`.
- For a real-model check without the window: build an `Orchestrator` on a `Database` in a temp
  folder under a `QCoreApplication`, with stand-in hooks that approve only read-only commands.
