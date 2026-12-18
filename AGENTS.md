# Rules for coding agents in this repository

Freehand itself loads this file into the first message of a session started here. Other agents that read `AGENTS.md`
do the same.

## Commands

```bash
uv sync --extra dev                                # set up
uv run pyflakes src tests .github/scripts          # lint; must print nothing
uv run pytest -q tests/test_runtime.py -k <name>   # targeted test (fast: run this while iterating)
uv run pytest -q tests/test_web_e2e.py --require-browser  # targeted real-browser test file
# Broad local core check (3 parallel shards, ~1.5-2 min); avoid single-threaded `pytest -q` (~15 min with Chrome):
uv run --no-sync python .github/scripts/ci.py parallel --shards 3 -- uv run --no-sync pytest -q --suite=core
```

While iterating locally, run `pyflakes` and only the directly affected test file(s); leave the full cross-OS and full
browser suite to GitHub CI rather than running single-threaded `uv run pytest -q` after every edit.

When changing `src/freehand/runtime/`, verify stdlib-only Python 3.9 imports:

```bash
uv run --no-project --python 3.9 python -I -c \
  "import sys; sys.path.insert(0, 'src/freehand/runtime'); import agent, providers, auth, shellenv, wsclient, calltrace"
```

When changing `desktop/`, run `python3 ../.github/scripts/npm_audit.py`, `npm run test:build-deps`, and
`npm run test:updates` inside `desktop/`.

## Layout

- `src/freehand/runtime/`: the agent loop and providers. Standard library only, and it must import on Python 3.9,
  because it is copied into benchmark containers. Do not add a dependency or 3.10+ syntax here
  (`from __future__ import annotations` is what makes the type hints work).
- `src/freehand/`: the command line and the interactive interface (prompt_toolkit, rich), Python 3.10+.
- `src/freehand/control.py`, `server.py`, `web/`: the browser interface (`freehand web`). Standard library and plain
  JavaScript, no build step and no dependency. `desktop/` is an Electron shell around it and holds no agent code.
- `src/freehand/mcp.py`: the MCP client behind `freehand mcp`. Servers are reached from bash; they are never turned
  into tools of the model.
- `src/freehand/prompt.md`: the system prompt.
- `tests/`: offline tests. `fakes.py` and `fake_providers.py` script the model APIs; `repl_driver.py` drives the
  interactive interface in a pseudo-terminal.

## Repository map

Freehand is an agent harness: the model gets a short descriptive system prompt and one `bash` tool, and manages its
own context. Human-facing interfaces add UI and tooling without changing what the model sees.

### Entry points and flow

- `freehand` -> `cli.main()` (`src/freehand/cli.py`). Subcommands: `login`, `logout`, `status`, `models`, `sessions`,
  `trace`, `skills`, `mcp`, `acp`, `web`, `stats`, `doctor`, `gc`, `update`, `check`.
- Terminal: `cli.py` parses args, `session.py` creates/loads a session directory and first-message context,
  `runtime/agent.py` owns the `Agent` loop, and `ui.py` plus `tui.py` render the interactive interface.
- Headless and benchmarks: `freehand -p ...` runs the same runtime; `runtime/run.sh` starts `src/agent.py` inside a
  task container with no packages, using the session-directory layout (`config.json`, `prompt.md`, `transcript.json`,
  `log/`, `.state/`).
- Browser: `freehand web` -> `server.make_server()`; `server.Hub` and `control.Controller` drive runtime sessions;
  `web/` is plain JavaScript/CSS/HTML with no build step. `daemon.py` keeps a background server for the desktop app.
- ACP: `acp.run()` exposes the agent over newline-delimited JSON-RPC on stdio; `acp_mcp.py` handles client MCP servers.
- Desktop: `desktop/main.js` is the Electron main process, `preload.js` is the IPC bridge, and `bundle_entry.py` /
  `scripts/bundle-cli.sh` build the bundled CLI. Electron holds no agent code.

### Source map (`src/freehand/`)

- Runtime (stdlib, Python 3.9): `runtime/agent.py` is the agent loop; `providers.py` holds the Responses, Chat,
  Anthropic and Copilot transports; `auth.py` handles ChatGPT sign-in, API keys and Google credentials;
  `calltrace.py` records every request losslessly; `compaction.py` is the optional/fallback summarizer;
  `copilot.py` is the Copilot SDK client and `pylaunch.py` starts helper Python processes safely; `imagefiles.py`,
  `progress.py`, `shellenv.py`, `wsclient.py` and `run.sh` cover images, reminders, environment policy, the stdlib
  WebSocket, and container startup.
- CLI and terminal: `cli.py` (commands), `ui.py` (Rich rendering), `tui.py` (prompt_toolkit input and pickers),
  `session.py` (session directories, settings, first-message context), `export.py`, `style.py`, `inputs.py`,
  `usercommands.py`, `suggestions.py`, `meter.py`, `stats.py`, `limits.py`, `attachments.py`, `connections.py`,
  `modelmetadata.py` and `modelicons.py`.
- Web and workbench backend: `control.py` (per-session controller), `server.py` (HTTP API and auth token),
  `workbench.py`, `workbench_state.py`, `gitflow.py`, `snapshots.py`, `terminals.py`, `terminal_child.py`,
  `html_preview.py`, `daemon.py`, `safepath.py`, `hooks.py`, and `mcp.py` (MCP clients).
- Web frontend: `web/app.js` and `app.css` (main app), `workbench.js` and `panels.js` (files, changes, Git, preview),
  `state.js`, `timeline.js`, `md.js`, `i18n.js`, `terminal.js`, `pen.js`, `suggestions.js`, `splash.js`, `auth.js`,
  `index.html` and the remaining CSS/SVG assets. Plain JavaScript, no build step.
- Integrations: `acp.py` and `acp_mcp.py` (ACP v1 over stdio), `copilot_bridge.py` (official Copilot SDK adapter),
  `integrations/harbor.py` (benchmark adapter), and `prompt.md` (system prompt).

### State on disk (`~/.freehand` or `$FREEHAND_HOME`)

- `config.json`, `auth.json` (0600), `AGENTS.md`, `skills/`, `commands/`, `models.json`, `history`.
- `sessions/<id>/`: one runtime directory plus `session.json` (cwd, created, mode); `log/journal.jsonl` records
  every event and powers resume replay and HTML export; full tool output lives in `log/outputs/`.
- `trace/<id>/`: lossless `blobs.jsonl` and `requests.jsonl` call record; kept outside directories the model can read
  or edit (`freehand trace` reads it).
- `snapshots/`: private per-working-folder Git repos for `/undo`; each session's `snapshots.json` lists checkpoints.
  The project's own repository, index and branches are never written.
- `workspaces/` (No project sessions), `worktrees/`, `web.json` (background server address), `copilot-sdk/`.

### Tests and CI

- `tests/` is offline. `tests/conftest.py` gives every test an isolated `FREEHAND_HOME` and removes real API keys;
  never call a real provider from a test. Node contract tests are `tests/desktop_*.js` and `tests/web_*.js`.
- Test helpers: `fakes.py` (`FakeResponses`, session helpers), `fake_providers.py` (`FakeAnthropic`, `FakeChat`),
  `fake_ws.py`, `repl_driver.py` (PTY CLI driver), `browser_ui.py` and `test_web_e2e.py` (Chrome via CDP).
- pytest options in `tests/conftest.py`: `--suite=all|core|browser`, `--shard=INDEX/COUNT` (SHA-256 of node id),
  `--require-browser`. The `chrome_binary` fixture marks browser tests; `FREEHAND_CHROME` overrides the browser path.
- CI entry point is `.github/scripts/ci.py` via `.github/workflows/ci.yml`; checks are `scope`, `quality`, `core`,
  `browser`, `runtime-python39`, `install-script`, `desktop-dependencies`, gated on `CI result`. Release workflows
  reuse it on the release commit; `nightly-live.yml` is the only real-provider smoke. Details in `docs/ci.md`.
- Documentation-only pull requests take a quick path only for the root docs allowlist and files under `docs/`;
  `AGENTS.md` is not on that allowlist, so editing it runs the full checks.
- Model-facing text (`prompt.md`, `tool_specs` descriptions, status line, harness notes, `session.context_block`) is
  frozen for ordinary changes: a change there needs benchmark evidence and prior agreement.

## Rules

- What the model sees (`prompt.md`, the tool descriptions in `tool_specs`, the status line, harness notes, the
  first message's context block in `session.context_block`) is not changed as part of another task. Ask first.
- Do not add a feature that decides something for the model: no plan mode, todo tool, sub-agent tool, automatic
  compaction or approval prompt.
- A change in behaviour comes with a test. Never call a real model API from a test.
- The version lives in four places that must match: `__version__` in `src/freehand/__init__.py`, `VERSION` in
  `src/freehand/runtime/agent.py`, `version` in `desktop/package.json`, and `desktop/package-lock.json`.
- Do not edit `CHANGELOG.md` in ordinary pull requests; maintainers update it at release time to avoid merge conflicts.
- Lines are at most 120 characters. Comments say why, not what.
- Never write credentials, tokens or the contents of `~/.freehand/auth.json` to a log, transcript or test fixture.
- Do not commit temporary debugging or reproduction artifacts (such as local `reproductions/` scripts or screenshots).
- After implementing a feature and verifying that its tests pass, commit your changes for that feature.
- Commit only your own changes; leave unrelated or pre-existing changes untouched unless explicitly asked to
  include them.
- Do not push or tag unless asked.
