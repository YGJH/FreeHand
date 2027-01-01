# Usage

## Commands

```bash
freehand login            # Continue with ChatGPT: requests count toward your ChatGPT plan (Plus or Pro)
freehand login anthropic  # or save an API key instead (also: login openai); it is asked for, never an argument
freehand status           # which credentials are there
cd your/project
freehand                  # interactive session in this directory
freehand -c               # continue the last session here (--resume to pick one)
freehand -p "fix the failing test"   # headless: activity on stderr, the final summary on stdout
freehand -p "..." --json  # headless with one JSON event per line on stdout
freehand -c -p "and now the tests"   # headless: the next message of the last session here (--resume ID for another)
git diff | freehand -p -  # headless: the task is read from standard input
freehand check            # a few small live requests that confirm the sign-in works end to end
freehand --provider anthropic        # Claude through the Anthropic API (ANTHROPIC_API_KEY)
freehand --provider openai-chat --api-base https://openrouter.ai/api/v1 --model <id> --api-key-env OPENROUTER_API_KEY
freehand models           # the models you can use (--provider for another provider's, --sync to refresh catalog)
freehand skills           # the skills a session here is told about
freehand acp              # ACP v1 over stdio for editors and other clients (see acp.md)
freehand web              # the same sessions in a browser window (see below)
freehand mcp              # MCP servers: list, add (--persistent for long-lived stdio), remove (see below)
freehand sessions         # list (--all), `sessions export <id> [-o page.html]`, `sessions rm <id>`
freehand stats            # token use over the last 7 days, next to Codex and Claude Code from their local logs
freehand doctor           # offline environment and security self-check (no API calls)
freehand gc               # reclaim disk space under ~/.freehand (--days 30, --dry-run)
freehand update           # upgrade with whichever tool installed Freehand
```

Without a ChatGPT sign-in, the OpenAI API key is used: `OPENAI_API_KEY`, or the one saved with
`freehand login openai`. With nothing to sign in with, an interactive session opens on the choices (continue with
ChatGPT, paste an OpenAI or an Anthropic API key, or how to set up a gateway or a local server) and sends nothing
until one is there; a pasted key is typed unseen and kept in `~/.freehand/auth.json` only. `/login` brings the same
list back at any time.

## Providers

| Provider | Flag | Credentials |
|---|---|---|
| OpenAI Responses (default) | none | `freehand login` (ChatGPT plan), `freehand login openai` or `OPENAI_API_KEY` |
| Anthropic Messages | `--provider anthropic` | `freehand login anthropic` or `ANTHROPIC_API_KEY` |
| OpenAI-compatible Chat Completions | `--provider openai-chat --api-base <url> --model <id> --api-key-env <VAR>` | the variable you name, or `freehand login --key-env <VAR>` |

Claude subscriptions cannot be used; Claude models need an API key.

Choose a frontier model, such as GPT-6-astra, Claude Opus 5.5 or Gemini 4 Carbon. Freehand leaves the decisions to the
model; with lower-tier models (GPT-6 Sol, Claude Sonnet 5.5, DeepSeek V4.1 Flash) the paper found each model's
first-party harness scoring higher.

`"provider": "anthropic"` in `~/.freehand/config.json` makes a provider the default, and so does
`freehand login anthropic --default`. The first credential you add decides it by itself. A saved key is kept in
`~/.freehand/auth.json`, which only your account can read; a key in the environment is passed on to commands.
Every setting is in [config.md](config.md).

## In a session

The conversation scrolls up: your messages, the model's replies as rendered Markdown, a run of commands as one line
("Read 2 files, ran 3 shell commands"), and a line whenever the model edits its own context. A command that failed
stays under that line with how it ended and the end of its output; Ctrl-O shows every command with all of its output.
While the model works, a line above the input names the command that is running and for how long. Below sit the
input and a footer with the model, context use and cost.

| Key | What it does |
|---|---|
| Enter | send; while the model works, the message is delivered at its next step |
| ↑, ↓ | go through what you sent; past the newest, back to what you were typing |
| ↑ on an empty input, while the model works | take back the last queued message before the model reads it |
| F2 | answer a pending question without losing your draft; ↑/↓ select or type, Enter confirms, F3 skips, Esc returns |
| Ctrl-R | search what you sent (also while the model works); the pick goes in the input |
| Ctrl-F | find words in the conversation: Enter or `n` older, `N` newer, Esc closes |
| Alt-↑, Alt-↓ (Ctrl-↑, Ctrl-↓) | go to your previous or next message in the conversation |
| End | back to the newest, after scrolling |
| Alt-P | switch model |
| Ctrl-L | draw the screen again |
| Alt+Enter, Ctrl-J | new line (Shift+Enter too, in terminals that tell it apart) |
| Ctrl-G, Ctrl-X Ctrl-E | write the message in `$VISUAL` or `$EDITOR`; what is saved comes back to send |
| Ctrl-Z | suspend to the shell; `fg` brings it back |
| Esc, Ctrl-C | stop the turn (the model call and the running command); the model keeps what it had written |
| Esc Esc | clear the input (↑ brings it back), or rewind to before one of your messages |
| Ctrl-V | paste an image (or drag an image file in) |
| Ctrl-O | show the commands' output in full (a running one as it comes), and fold it again |
| PgUp, PgDn | scroll the conversation |
| Ctrl-D | quit; the conversation stays in the terminal's scrollback (while the model works, a second Ctrl-D) |
| `?` | list the shortcuts |

Type `/` for commands and `@` for files (the model reads a file itself if it wants to). A long paste is shown
collapsed. Start a line with `!` to run a command yourself and share its output with the model; `!!` runs it without
sharing.

| Command | What it does |
|---|---|
| `/model`, `/effort`, `/thinking`, `/theme`, `/resume` | arrow-key pickers; `/model` also takes a name it does not list |
| `/theme auto` | follow terminal appearance where supported; run again to recheck the background |
| `/resume` keys | Ctrl-A every folder's sessions, Ctrl-R rename, Ctrl-D delete (to `~/.freehand/trash`) |
| `/init`, `/review` | ask the model to write an AGENTS.md for this repository, or to review the uncommitted changes |
| `/goal` | set a persistent goal (`TEXT` or `--auto TEXT`; `/goal review`, `/goal pause\|resume\|done\|final\|off`) |
| `/context` | open the model's editable transcript in `$EDITOR` |
| `/compact` | summarize older context into a checkpoint to free tokens (between turns) |
| `/skills` | the skills this folder's sessions are told about |
| `/add-dir` | add a folder to this project's `@` file completion (optional path argument) |
| `/remove-dir` | remove an additional folder from this project's `@` file completion (optional path argument) |
| `/diff` | what the files changed since your last message (`/diff all`: the whole session; `/diff PATH` for one) |
| `/undo` | restore the files to before one of your messages, one turn at a time |
| `/copy` | copy the model's last reply as Markdown; `/copy N` the Nth from the end, `/copy code` a code block |
| `/fork` (or `/branch`) | go on in a copy of this session; it stays as it was (`--resume ID --fork` from the shell) |
| `/vim` | vim keys in the input, or the usual ones again (`editor_mode` in config) |
| `/mouse` | leave selection and scrolling to the terminal, or take them back (`mouse` in config) |
| `/export` | save the session as a self-contained web page |
| `/status`, `/usage` | model, credentials, context, token use, MCP servers and skills |
| `/new` (or `/clear`), `/rename` | start a fresh session (in the same folder, as trusted as this one), name this one |
| `/mcp` | your MCP servers; pick one to list its tools (`/mcp NAME`) |
| `/login` | continue with ChatGPT or paste an API key (typed unseen) |
| `/logout` | remove the ChatGPT sign-in or a saved key; asks which when there are several |
| `/help`, `/quit` (or `/exit`) | commands by group and the keys; leave |

**Goal mode.** `/goal TEXT` starts a lightweight goal. After each normal reply the model receives
`keep going, don't give up.`; when the reviewer has advice, the next round adds at most one short
`Reviewer advice:` line (and a reminder for the next two rounds) instead of the full spec state. Every third
stop the configured goal reviewer returns structured JSON: a verdict (`continue`, `achieved` or `needs_human`)
plus optional short advice, explanations and suggestions. Only `achieved` ends the goal. A legacy reviewer
that still answers `goal achieved.` or `keep going, don't give up.` is accepted. `/goal` shows the round,
effective review cadence, next review, reviews, cost, elapsed time, current advice and any configured budget;
`/goal off` clears it. Choose **Goal reviewer** in Settings → General (a saved connection, with an optional model
override); `/goal` is disabled until one is set. In `config.json`, `goal_reviewer` is
`{"connection": "<saved connection id>", "model": "<optional>"}` or a direct connection object (`provider`,
`model`, `api_base`, `api_key_env`, `auth`). The command works in the terminal and the browser interface.
A `goal_cost_reminder_usd` setting gives a one-time notice when the goal's cost passes that amount, without
stopping the goal. `goal_budget` in `config.json` accepts finite legacy limits such as
`{"max_rounds": 20, "max_wall_clock_s": 7200, "max_cost_usd": 5.0}`. A new goal cannot silently replace an
active or paused goal; use `/goal off` or `/goal --replace ...` to replace it. The reviewer receives read-only
workspace evidence: file list, git status/diff summary, and recent commands, bounded to keep its cost small.
Goal sessions also enable rolling context compaction by default (`threshold_tokens: 150000`) unless the session's
config sets `compaction` explicitly. Before summarizing, goal mode prunes older tool outputs, tool-call arguments
and assistant reasoning text to short placeholders while keeping the most recent ones (`tool_output_max_chars`
defaults to 2048 in goal mode), drops all but the latest 20 status lines and 5 progress reminders, and prunes
again only after at least 16000 tokens of new context since the previous prune so the prompt prefix cache stays
valid. Goal sessions and runner workers
use the shorter goal system prompt in `src/freehand/goal_prompts/system.md`;
normal sessions keep `src/freehand/prompt.md`. Spec goal rounds keep one working transcript across rounds: the
first prompt carries the full goal contract; later rounds carry only the target and `keep going, don't give up.`,
and on a reviewer round add the reviewer advice.
While a goal loop is active, a round ends normally after 300 tool calls or 1800 seconds of one turn
(`goal_round_tool_calls` and `goal_round_seconds` in the session's `config.json`), so the evaluator and reviewer run
periodically even while the model keeps issuing tool calls. These are soft thresholds checked after a complete tool
batch; a running background command defers the boundary, and paused goals, runner mode and ordinary sessions
are unaffected. Set either key to `0` to disable it.

**Contract-driven goal loops.** `/goal --auto TEXT` starts in setup mode: the main model works on the task and
creates `goal/spec.json` (version 2), its brief and evaluator. Once a valid contract is present, core freezes it
and the round-based loop starts. The main model may not change the frozen contract; only the reviewer may update
it through a reviewer contract patch. The spec contains the objective, an optional brief file, the evaluator
contract, budgets, review settings, directions and an optional final gate:

```json
{
  "version": 2,
  "objective": "improve the solver accuracy",
  "brief": "brief.md",
  "success": {
    "artifact": "solver.py",
    "validator": "python -m py_compile {artifact}",
    "evaluate": "python eval.py --artifact {artifact}",
    "metric_key": "accuracy",
    "direction": "max",
    "target": 0.95,
    "min_delta": 0.001,
    "repeats": 3,
    "timeout_s": 60,
    "frozen_files": ["eval.py"]
  },
  "budget": {
    "max_rounds": 40,
    "max_cost_usd": 10,
    "max_wall_clock_s": 3600,
    "deadline": "2026-12-31T00:00:00Z",
    "max_no_progress_rounds": 5,
    "on_no_progress": "pause"
  },
  "review": {"every": 1, "allow_achieved": false, "stall_rounds": 4},
  "directions": ["try a new feature", "tune hyperparameters"],
  "rules": ["Do not talk to other competitors."],
  "autonomy": {"until_achieved": false, "needs_human_pauses": true, "ignore_budgets": false},
  "versioning": {"git": true, "branch_prefix": "goal/", "push": false},
  "final": {"evaluate": "python eval.py --final {artifact}", "metric_key": "accuracy", "direction": "max",
            "target": 0.95, "timeout_s": 300}
}
```

`evaluate` must print a JSON object containing `metric_key` (whole stdout or a line). `{artifact}` is replaced with
the shell-quoted absolute artifact path; `artifact`, `brief` and `frozen_files` must stay inside the working
directory, and frozen files are hashed at start (changing one pauses the goal). The baseline runs at attempt `000`
and each round records `attempts/NNN/record.json`, an artifact copy when small enough, and an append-only
`ledger.jsonl` under `.state/goal/`. Each round record also keeps its wall time (`elapsed_s`), evaluator time
(`eval_s`), the usage delta for that round (`usage`: input/cached/output/reasoning tokens, model calls, tool calls,
model latency and cost), activity counters (`poll_calls`, `poll_wait_s`, `experiment_calls`, `experiment_s`,
`failed_tool_calls`, `repeated_tool_calls`), retained context sizes by kind (`context`), pruned character counts
(`pruned`), the last action and change summary (`method`, `change_summary`), and `delta_vs_best` (positive means
progress). The reviewer's state summary shows totals, the last round, a since-best line, recent versus previous
window comparisons, activity and retained-context lines, and reviewer time/cost, so it can judge token and time
spend alongside progress.
A round is kept only when it improves on the verified best by at least `min_delta` (a strict improvement is
always required, even when `min_delta` is 0); otherwise it is discarded, and invalid runs are counted as no
progress. A discard only records the decision: the goal never rolls the working tree back, and byte-identical
artifact snapshots share one stored copy. A round cut by the soft boundary whose artifact is byte-identical to the previous round is marked
`checkpoint` instead of counting as no progress, so a cut mid-investigation does not trigger stall handling; a
second consecutive checkpoint round counts as one no-progress round.
When `target` is reached the optional
`final` gate runs once; otherwise the goal is achieved by the deterministic check. Budget limits stop or pause the
loop. The reviewer (if configured) returns structured JSON advice (`continue`, `steer`, `stalled`,
`needs_human`, `achieved`) and steers the next round; `review.every` defaults to `2`, so every second round gets a
review, and `null` disables periodic reviews while `stall_rounds` can still trigger one. Optional
`review.every_seconds` and `review.every_cost_usd` also trigger a review once that much wall time or recorded spend
(including delegated child sessions) has passed since the last review. `/goal` shows the verified
best and last metric, `/goal pause` and
`/goal resume` pause and continue from the ledger, `/goal done` marks the goal achieved, `/goal final` runs the
final gate once, and `/goal off` clears the goal. Interrupting a turn pauses the goal instead of clearing it.

Spec-mode continuations are deliberately small: the initial spec message has the goal contract, and every round
after it sends only `Target: <metric> <direction> <target>` (or `not set`) followed by `keep going, don't give up.`.
On a reviewer round the continuation also includes the reviewer advice; other rounds do not repeat earlier advice.
The working transcript is kept across rounds, so the agent retains its earlier work and experiment state while
older tool outputs are pruned and compaction applies. The evaluator, ledger, reviewer state summaries and `/goal`
still record verified best, last result, no-progress rounds, duplicate attempts, budget and directions. If
`review.stall_rounds` is omitted it defaults to 2 no-progress rounds, so the configured reviewer is asked to steer
by the second stuck round; an explicit null disables that trigger. `rules` defaults to
`["Do not talk to other competitors."]`. When the spec sets `rules`, it must be a list of non-empty strings; the
default rule is appended if no rule already matches it (ignoring case and a trailing period). The rules are
normalized into the spec snapshot and hash, listed in the initial spec message, included in reviewer state
summaries, and shown in the goal report header.

`autonomy` defaults to `{"until_achieved": false, "needs_human_pauses": true, "ignore_budgets": false}`. With
`until_achieved` true, non-fatal progress pausing keeps going instead: the no-progress policy (`on_no_progress`
`pause` or `stop`) and a reviewer `stalled` verdict become a warning and the loop continues, and a reviewer
`needs_human` verdict becomes a warning plus stored advice instead of a pause. When `needs_human_pauses` is
omitted or null it follows `until_achieved`, so setting only `until_achieved: true` stops reviewer needs-human
pauses; set `needs_human_pauses: true` to keep them.

`ignore_budgets` is a boolean that defaults to `until_achieved` when omitted or null. When true, goal runs ignore
the spec budgets `max_rounds`, `deadline`, `max_wall_clock_s` and `max_cost_usd` completely, so the goal keeps
going until it is achieved unless the user controls or stops it. The runner supervisor also skips its
unknown-cost pause in that mode, and the no-progress policy still emits warnings and advice. Set
`ignore_budgets: false` to honor those hard budgets, which stop or pause the goal. Fatal runner or provider
errors, stale runners and explicit user controls (`/goal off`, pause, interrupt and control stop) still pause or
stop the goal. Quota and budget control is left to the user externally; the goal does not stop for ignored spec
budgets. User review and acceptance remain through the deterministic target, the optional `final` gate,
`/goal done` and the interfaces.

`versioning` defaults to `{"git": true, "branch_prefix": "goal/", "push": false}`. `git` and `push` are booleans;
`push: true` is rejected because goal runs keep branches local. `branch_prefix` must be a safe git branch prefix:
letters, digits, `.`, `_`, `-` and `/`, with no leading `-`, no `..`, no leading `/`, no trailing `/` (except
the default `goal/`) and no `//`.
Freehand core validates this block only; branch creation and commits are implemented by the built-in
`freehand goal runner` orchestrator (see [goal-runner.md](goal-runner.md)).

**Automatic goal loops.** `/goal --auto TEXT` takes only the goal description. Its first message is `Goal: <goal>`
plus a short project-layout note when the project has no contract files yet. If `goal/brief.md`, `goal/spec.json`,
`HANDOFF.md` or an evaluator already exists, the first message is only `Goal: <goal>` so the model reads the
project itself. The main model creates or updates `goal/brief.md`, `goal/spec.json`, the evaluator and validator
during setup; once a valid spec exists, Freehand core validates it, records the baseline, freezes the contract and
starts the durable ledger. The project layout is:

- `goal/spec.json`: the version 2 spec.
- `goal/brief.md`: the user goal, artifact, metric and rules.
- Evaluator, validator and data files chosen by the model under `goal/` (or other paths inside the project).
- `goal/frozen.json`: the core-written manifest with `version` 1, normalized `goal_text` and `goal_hash`,
  `spec_path`, `spec_hash`, the `frozen` map of frozen file paths to SHA-256 hashes, the baseline result
  (`valid`, `metric`) and `frozen_at`.

The model instructions include the mandatory rule `Do not talk to other competitors.` and require a
deterministic out-of-band evaluator that prints a JSON object containing the metric key, validates the artifact or
output, does not trust candidate-reported scores, and returns a valid finite baseline metric on the current
project/artifact. The spec's `success.frozen_files` must list at least one evaluator, validator or data file; core
does not hardcode evaluator paths. The initial prompt asks for bounded autonomy (`until_achieved: false`,
`needs_human_pauses: true`, `ignore_budgets: false`), finite `budget` limits and a `review` cadence (`every`,
`stall_rounds`), plus `versioning` `{"git": true, "branch_prefix": "goal/", "push": false}`. After the contract
is frozen, the main model cannot change `goal/spec.json`, the brief or frozen files; core restores the frozen
snapshot if it detects a change. The reviewer maintains the contract and can patch fields such as `target`,
`direction`, `min_delta`, `timeout_s`, `metric_key`, `evaluate`, `validator`, `rules`, `directions`, `review`,
`brief` or `files` in its JSON reply. Spec continuations send only the target, the round's keep-going line, and
reviewer advice on reviewer rounds.

A later `/goal --auto TEXT` reuses an existing valid `goal/spec.json` immediately only when it is bounded and its
recorded baseline still matches the evaluator; an unbounded or stale existing contract stays in setup and shows the
validation error in its continuation until the main model updates it. Otherwise setup rounds record
`contract_pending` without blocking the main model until a valid contract exists. `goal/frozen.json` records the
current goal hash, spec hash, frozen file hashes and baseline so later runs can inspect or reuse the contract.
The spec's remaining wall-clock and cost budgets are applied to the running agent before each goal turn, so a
budget can stop a long round instead of waiting for the round to finish. Auto goals trigger an early first review
before the configured periodic cadence.
Reviewer input includes one bounded recent-session context stream (assistant messages, reasoning, tool
calls/results and changes) plus the latest ledger, workspace evidence and, if needed, conversation fallback.
Optional `review.evidence` entries (`path`, optional `section` and `tail_chars`) add bounded,
provenance-tagged and untrusted project excerpts; excerpts already present in recent context are skipped.
Setup continuations show the contract-pending validation error, and a frozen or restored contract produces one
short lifecycle notice instead of silent retries. Reviewer JSON
may include an optional `research` object with `bottleneck`, `direction`, `next_experiment`, `stop_doing`,
`confidence`, `evidence_ids`, `recommend_replan` and `search_limited`; these are advisory steering only. Main
agents can ask the reviewer for help with `freehand goal ask "question"`; `/goal review` asks for one manual
review without advancing a round or rerunning the evaluator.

**Research inbox.** A v2 spec may add an optional `research` block so project-owned tools can feed external
findings to the loop without giving the harness any built-in web researcher:

```json
"research": {
  "inbox": "research/inbox.jsonl",
  "command": ["python3", "goal/research.py"],
  "every_rounds": 4,
  "every_seconds": 1800,
  "timeout_s": 60,
  "max_output_chars": 4000
}
```

At least one of `inbox` or `command` is required. An inbox is a project-relative `.jsonl` file under `research/`
(never a runner protocol file); missing inbox files are empty, not an error. Each line or command output record is
`{"source": "...", "summary": "...", "revision": "...", "evidence": "research/evidence/file", "candidate":
"research/candidates/file"}`; `source` and `summary` are required, referenced files must exist, stay inside the
project without symlinks, and fit size limits (16 KiB record, 1 MiB evidence, 64 MiB candidate). Findings are
deduplicated by normalized source, summary and referenced content hashes, stored under
`.state/goal/research/`, and never added to the ledger or used to change scores, stalls, budgets or contracts.

The optional producer `command` is an argv list run with `shell=False`, a fixed project working directory, an
allowlisted environment (no provider credentials), bounded stdout, process-tree timeout, a single-flight lock and
exponential failure backoff. It needs an invocation grant: `freehand goal run|resume --allow-research-command
SHA256` or `freehand goal research --allow-research-command SHA256`. `freehand goal research --status` prints the
required digest for the current spec, command and producer script contents; interactive `/goal
--allow-research-command SHA256 ...` sets the same grant for that process. The producer reads one JSON object on
stdin (`version`, `trigger`, `question`, `round`, `objective`, `best_metric`) and prints a JSON object with
`findings`, a JSON array, or JSONL. Findings are ingested on each completed frozen round (not setup, paused or
stopped) before the review trigger; the producer runs when `every_rounds` or `every_seconds` has elapsed since its
last attempt (default `every_rounds: 4`).

The main agent receives at most one sanitized continuation line per review round:
`Research (untrusted; verify) [R000001] source: summary (+N pending)`, at most 300 characters, and only the
included ID is acknowledged. The reviewer gets a bounded `<<<UNTRUSTED_DATA research inbox (new findings)>>>`
block (at most 1500 characters) and its cursor advances only after a successful parsed review. Runner mode writes
the packet to the control file once per generation; the built-in worker brief consumes it once and acknowledges
through status `research_generation_seen`. `freehand goal research [--session SESSION] [--json]` prints status
(default), `--ingest` consumes the inbox only, and a positional question invokes the authorized command once with
`trigger: "manual"` without calling the reviewer. Legacy `/goal TEXT` has no research inbox.

**External runner supervision.** A spec may include a `runner` block so an external, detached process drives the
rounds instead of the model:

```json
"runner": {
  "command": "freehand goal runner --spec goal/spec.json --project . --workers 2 --hours 8",
  "attach_only": false,
  "status_file": "research/status.json",
  "control_file": "research/control.json",
  "ledger_file": "research/ledger.jsonl",
  "pid_file": "research/runner.pid",
  "log_file": "research/runner.log",
  "poll_s": 10,
  "stale_s": 300
}
```

Freehand ships a parallel worker orchestrator for this protocol as `freehand goal runner`; it takes
`--spec PATH --project DIR --workers N` plus attempt, budget and delegate flags. See
[goal-runner.md](goal-runner.md) for its options, spec `runner` block example, local git versioning, ledger rows,
status/control schema and tests.

`command` is required and the paths are relative to the working directory, defaulting as shown. `ledger_file` is
read (last 8 entries) as reviewer evidence; the core supervisor does not score it. Freehand creates
the control file (`{"version": 1, "revision": 0, "pause": false, "stop": false, "reason": null, "advice": []}`)
and, unless `attach_only` is true, starts `command` detached with its output appended to `log_file` and writes its
PID (and process group on POSIX) to `pid_file`. The runner writes progress to `status.json` (`status`, `phase`,
`heartbeat_at`, `rounds`, `best`, `last_eval`, `no_progress_rounds`, `spend`, `message`, `achieved_by`, ...) and
reads `pause` and `stop` from the control file. Headless `freehand goal run` and `resume` supervise the runner,
polling every `poll_s` seconds, pausing when the heartbeat is older than `stale_s`, applying budgets, and ending
on `achieved`, `paused`, `stopped`, `needs_human` or `error`. The configured goal reviewer also reviews runner
progress on the spec's `review` schedule (`every` completed rounds, default `2`, or `stall_rounds` no-progress
rounds); its
advice is appended to the control file's `advice` list as `[round N] ...` (newest last, last 4 kept), and reviewer
cost is included in goal spend. A reviewer `achieved` verdict stops the goal when `review.allow_achieved` is true
(the default) and the verified best meets any configured target; set `allow_achieved: false` to override it and
require a deterministic target, final gate or `/goal done`. When the spec has a `final` block, a runner-reported
`achieved` runs that one-shot final evaluation against the protected best artifact snapshot before confirming the
goal. In the terminal and browser interfaces `/goal`
refreshes runner status when shown, and `/goal pause`, `/goal resume` and `/goal off` update the control file
without sending a model turn.

**Headless goal runs.** `freehand goal run (--spec PATH | --auto TEXT) [--cwd DIR] [--json]` creates a headless
session and runs the same loop to achieved, paused or stopped. With `--auto` the goal starts in setup mode;
when a valid spec exists core freezes the contract and the goal loop continues; a spec with a runner block is
supervised headlessly. `freehand goal ask QUESTION [--session SESSION]` asks the reviewer for advisory help
without advancing a round. `freehand goal resume SESSION`, `status [SESSION]`, `pause [SESSION]`,
`done [SESSION]`, `final [SESSION]` and `off [SESSION]` inspect or control an existing session's goal. With `SESSION` omitted they use the latest session
in the current directory. `--json` prints machine-readable events, and exit codes are 0 for achieved or completed,
2 for errors, 3 for a budget or stopped goal, 4 for a paused goal, and 130 for an interrupt. Model and effort flags
apply to `run` and `resume`.
`freehand goal score --spec PATH --cwd DIR --attempt-dir DIR [--json]` runs the spec's out-of-band evaluator on one
attempt directory and prints the verified result.
`freehand goal runner --spec PATH [--project DIR] [--workers N] ...` runs the built-in parallel worker
orchestrator in the foreground and speaks the runner status/control protocol supervised by `freehand goal run`
and `resume`; see [goal-runner.md](goal-runner.md) for all options and details.
`freehand goal verify [SESSION] [--json]` audits a goal offline: it checks the spec snapshot, the append-only
ledger against the attempt records, deterministic keep/discard selection, artifact copies and hashes, frozen files,
final/reviewer gates and cost fields, exiting 0 when clean and 1 on issues. `freehand goal report [SESSION] [--json]
[--write]` renders the objective, status, best metric, spend, reviews, verification result and attempts table as
markdown; `--write` also saves it to `report.md` under the goal run directory (`research/report.md` for runner
mode). When runner ledger rows carry local git metadata, the report also shows the repo, best branch/commit,
and a `Git` column with each attempt branch and commit.

Additional folders are saved in your local Freehand settings for the selected project. The `@` picker inserts
absolute paths for their files. Other projects have their own lists; the working directory and file preview and
undo boundaries stay the same. In web and desktop, the project picker's **Additional folders…** menu also manages
these folders.

With `auto`, supported terminals notify Freehand when their appearance changes. Other terminals are detected at
startup; run `/theme auto` again to request a fresh background reading. Explicit `light` and `dark` selections stay
fixed. If the terminal does not answer a fresh query, the current palette stays in use.

A word after `/` that is no command is not sent to the model: Freehand says so and offers the closest one.

A turn longer than 30 seconds rings the terminal bell when it ends; set `"notify": "system"` (macOS notification) or
`"off"` in `~/.freehand/config.json`.

## What the model is given

The first message of a session carries the environment (cwd, OS, shell, date, git root), your own
`~/.freehand/AGENTS.md` if you keep one, every `AGENTS.md` from the repository root down to the current directory
(`CLAUDE.md` where a directory has no `AGENTS.md`), and one line per skill. The system prompt is
[`src/freehand/prompt.md`](../src/freehand/prompt.md): seven lines.

## Skills

A skill is a directory with a `SKILL.md` that opens with its name and description (the
[Agent Skills](https://agentskills.io) format):

```markdown
---
name: release
description: Cut a release: bump the version, tag, build, publish.
---
1. ...
```

The default profile looks in `~/.agents/skills/` (shared, read-only in Settings), then `~/.freehand/skills/`.
If you set `FREEHAND_HOME` to a different directory, only `$FREEHAND_HOME/skills/` supplies personal skills.
In a trusted folder Freehand also checks `.agents/skills/` and `.freehand/skills/` in the repository root and
then the current directory. A later skill with the same name wins. Your home directory is not a project override.

`freehand skills` (or `/skills`) lists available skills. `/NAME` asks the model to use one. Normally the model
sees the name, description and path and reads the file when a task matches. Set `disable-model-invocation: true`
in the header to keep a skill manual-only. If a header starts with `---` but does not close within 64 KiB,
Freehand also keeps the skill manual-only.

### Your own commands

A Markdown file in `~/.freehand/commands/` (and, in a folder you trust, in `.freehand/commands/` of the repository)
is a command named after it, in the terminal and the browser: `/fix-issue 42` sends the text of `fix-issue.md`,
with `42` put in at `$ARGUMENTS` (or after the text). A `description:` between `---` lines at the top is shown in
the `/` menu. It sends a message as you would type it; Freehand's own commands keep their names.

## MCP servers

Freehand gives the model one tool, bash, and MCP does not change that: a server is reached with a command.

```bash
freehand mcp add files -- npx -y @modelcontextprotocol/server-filesystem ~/notes   # a server started as a process
freehand mcp add docs --url https://example.com/mcp --header 'Authorization=Bearer ${DOCS_TOKEN}'   # one over HTTP
freehand mcp                      # list them; `freehand mcp remove NAME` removes one
freehand mcp tools files          # a server's tools, one line each
freehand mcp tools files read_file   # one tool with its description and input schema
freehand mcp call files read_file '{"path": "todo.md"}'
```

Servers are kept under `mcp_servers` in `~/.freehand/config.json`. `${NAME}` in `--env` and `--header` values is
read from the environment at each call, so a token does not have to be in the file.

A server that asks for OAuth (it answers `401` with a `WWW-Authenticate: Bearer resource_metadata=...` header) needs no
header and no setup. Add it by its URL; the first call that gets the `401` opens your browser to sign in, and from then
on Freehand keeps the sign-in going by itself:

```bash
freehand mcp add docs --url https://example.com/mcp
freehand mcp tools docs           # first call: the browser opens (the link is printed too), then the tools are listed
freehand mcp login docs           # the same sign-in on request, e.g. to switch accounts; `logout` forgets it
```

Freehand finds the server's authorization server (RFC 9728 and RFC 8414), registers a client there (RFC 7591), and
signs in with the authorization code flow and PKCE through a loopback address. The tokens are kept in
`~/.freehand/mcp-oauth.json` (readable by your account only) and the access token is sent as `Authorization: Bearer`.
It is renewed from the refresh token before it expires, or once after a `401`, and calls that run at the same time
share one renewal. If the server refuses the refresh token, the next call signs in again. The sign-in link is printed
on standard error, so a command run by the model, or over SSH, shows it. `FREEHAND_MCP_AUTOLOGIN=0` turns the
automatic sign-in off, leaving it to `freehand mcp login`. A server that does not allow registering a client takes
`"oauth": {"client_id": "...", "client_secret": "${NAME}", "scope": "..."}` in its `mcp_servers` entry. An
`Authorization` header of your own, as above, is used instead of a sign-in.

A session whose first message is sent while servers are set up is told their names and the `tools` and `call`
commands, nothing more. The model lists a server's tools when it wants them, so no tool description is in the
context before that, and a session without servers starts as it always did.

A server is started (or connected to) for each call, with your permissions, like any other command. Tools are all
this client asks a server for; a server's own requests (sampling, roots, elicitation) are declined. A repository cannot add servers.

## In a browser, and the desktop app

```bash
freehand web              # opens http://127.0.0.1:8080/ in your browser; Ctrl-C stops it
freehand web --no-open --port 8123
```

The port is the same on every launch: 8080, or the one `--port` names (if another program holds 8080, that launch uses
a free port and says so). Its sign-in token is kept in Freehand's home (mode 0600), so a bookmark to the plain
address stays signed in across restarts; `#<session-id>` in the address is only the conversation open in that tab.
Typing `localhost:8080` also works: it redirects to `127.0.0.1` so the saved sign-in is shared.

These are the same sessions as in the terminal: one started here continues there with `freehand --resume`, and the
other way round. The page is its own interface, not the terminal's redrawn.
See also the [interface controls guide](web-ui.md) for previews, code wrapping and panel shortcuts:

- **Conversations.** Use `+` beside **Conversations** to start without a project, or choose **No project** from
  **Work in** on the welcome page. The desktop app starts here when it has no saved selection; `freehand web` starts
  a new conversation in the folder you launched it from instead of an earlier browser folder selection (the last
  conversation is reopened when it still exists). No directory is created until you start a session. Each new
  session gets `~/.freehand/workspaces/<session-id>/` as its working directory (`$FREEHAND_HOME/workspaces/` with a custom home).
  Its files persist across restarts. These sessions appear directly in **Conversations**, separate from
  **Projects**. The session menu's **Copy working directory** gives you the path. Forks share that directory, just as
  project sessions share a folder; deleting a conversation or running `freehand gc` does not delete these files.
  Remove a workspace yourself when you no longer need it. Commands still run with your permissions, not in a sandbox.
- **Files in replies.** Click a local Markdown link (`[review](output/review.pdf)`) to open a document in its
  default application. Use the `⋯` next to it, or right-click it, for **Show in Finder** (macOS), **Open in Preview**
  (PDFs and images on macOS), **Preview in sidebar**, **Download**, and **Copy path**. Images in replies also
  have the right-click menu. Sidebar previews are read-only, with file tabs and Markdown source/rendered modes.
  Relative paths use that session's working directory, including **No project**; saved conversations work too.
  Paths with spaces can use angle brackets (`[review](<output/review draft.pdf>)`) or URL encoding (`%20`).
  Files must be in the working directory, the session directory, or a system temporary directory. Missing files
  show an error. Scripts, executables and unknown file types can be revealed or downloaded, not launched from a
  reply. Downloads are limited to 100 MB. Native actions run on the machine hosting Freehand, even in a browser.
- **The conversation.** Your messages, the model's replies as Markdown, and between them the model's work: what
  it thought, as quieter text (`show_thinking` makes that one line each to open, or hides it), and each run of
  commands as one line ("Ran 6 commands · 1 failed") that opens to the commands and their output as it comes.
  Where the model edited its own context, a rule crosses the conversation and says by how much; while a command
  that names the transcript runs, the rule says "The model is editing its context".
  While the model works, the line above the input says so ("Thinking", "Working", "Writing") and the input's
  edge breathes. When the turn is over, all of that folds into one line above the answer ("Worked for 2m 10s ·
  14 commands"), which opens again on a click.
- **What changed.** A chip in the header says how many files changed since your last message (since the one before
  it after an undo), even while the model works; it opens the diff, with "Undo these" (the terminal's `/undo`).
  **Split** compares old/new side by side; **Wrap** wraps long lines. Files can fold independently, and live
  refresh keeps the reading position. Panels can be resized by dragging their separators (arrow keys also work).
  Beside a narrow window's conversation the diff takes the sidebar's place; a click beside it closes it.
- **Going back.** Hover one of your messages: "back to here" rewinds the conversation, the files, or both, and
  puts the message back in the input with its images (the terminal's Esc Esc), to change and send again.
- **The model's context.** "Look inside the model's context" in the session's menu (`…`, which also says how full
  the context is and what the session has cost) opens the transcript the model reads and edits, item by item with
  its share of the tokens. It is for looking; nothing there changes it.
- **The input.** `/` lists the commands, `@` finds a file, `!command` runs in your own shell and shares the output
  with your next message (`!!command` does not share), images are pasted, dropped or attached; a text or other file
  attached or dropped is sent by its local path, and in a browser by a copy kept with the session. In the desktop app,
  files appear as removable cards with their name, type, size and an optional native preview; the model receives the
  local path. Hold Shift while dropping to insert an editable path instead. Your own commands (below) are listed
  after `/`. Enter while the model works sends the message to its next step, or, with a GPT-6 model at OpenAI, steers
  the response it is
  writing (below). Cmd/Ctrl-Enter queues a separate follow-up until the turn finishes; Shift-Enter adds a new line,
  and Esc stops the model. A queued message can be taken back ("take back") until the model reads it;
  ones a stop left unsent come back into the input. ↑ and ↓ go through what you sent, as in the terminal. What you
  type stays in the input when you pick a model, switch sessions or reload, and anything that comes back to the
  input (a rewound message, a suggestion) goes before it, never in its place, and Cmd+Z takes it back. A failed
  turn has "Try again", which sends the message once more. A word after `/` that is no command stays in the input
  to correct; a path such as `/usr/local/bin …` is sent. `!command` says it is running, and Esc stops it. Esc keeps
  what the model had written of its reply, for it to go on from. Math in replies ($…$, $$…$$, \(…\), \[…\]) is
  set as math.
- **Model and effort.** The chip by the send button opens one panel: type to narrow the models (a name the
  service does not list can still be used), ↑ ↓ and Enter pick one, and the reasoning effort is under them. The list
  is fetched when the page opens and kept, so the panel does not wait for a gateway. A model's star (⌘D for the
  highlighted one) keeps it among the favorites; favorites and recent choices are kept in this browser, separately
  from model configuration.
- **Finding things.** ⌘K opens a switcher for sessions (including their contents), projects and existing interface
  actions; the shortcut button beside Settings opens it too. In the desktop app ⌘F finds
  your messages and final replies (⌘G for the next match). Choose **Include agent work** in the search scope
  menu to also find intermediate updates, commands and output. If only the work matches, **Search agent work →**
  switches scopes without retyping. ⇧⌘O starts a new session in a browser, which keeps ⌘N for itself.
- **Settings.** General (how the model's thinking shows, the editor files open in, a notification when a reply is
  ready while you are elsewhere), Appearance (light or dark, type, density, language), Shortcuts, Models (sign in
  with ChatGPT or save an API key), Context, MCP servers (add, check, remove), Skills, Usage, Workspaces, Trash,
  Advanced (the defaults new conversations start with) and About.
- **Projects.** The sidebar lists the folders you have worked in, each with its sessions. `+` beside "Projects"
  opens a folder chooser: click through directories (or type a path) and choose the folder to work in; `+` beside a
  project starts a session in it; its menu takes it off the list (the sessions stay,
  and working there again brings it back). "New conversation" starts one in the project you are in.
- **Sessions.** Search (the magnifier, across Conversations and Projects; it finds projects by name too), rename
  (F2, or Enter on the title), pin to the top, archive (off the list; the Conversations or project menu lists them,
  and search still finds them),
  export as a web page or Markdown, delete (the session moves to `~/.freehand/trash/`; nothing is erased). A
  session the terminal or another window is working on shows the work as it happens; what you send meanwhile waits
  in the input. With notifications on, a session that finishes in the background says so, and the tab's title
  starts with ● while one works.

Keys: `⌘N` / `Ctrl+N` new session, `⌘K` search sessions, `⌘B` the sidebar, `⌘/` every key, `⌘,` settings, `F2`
rename.

Not there: editing the transcript by hand (`/context` in the terminal opens it in your editor).

The server listens on 127.0.0.1 only and answers only requests that carry the token in the address it printed (the
page keeps it in this origin's storage, not a cookie). Anyone who has that address while the server runs can run
commands as you, so do not share it, and do not put the port behind a proxy.

The desktop app in [`desktop/`](../desktop/README.md) is a window around this page, with the system's folder dialog,
an application menu, and a mark in the Dock when a turn ends in the background. Its server keeps running when the
app quits, so turns that are running carry on, and the app shows them when it opens again; the server ends by itself
after ten minutes with nothing running and no window open.

## Headless runs

`freehand -p TASK` works on one task and prints the model's summary on stdout; what it does on the way goes to
stderr. The exit status is 0 when the run ended normally, 1 on an error or a reached usage limit, 2 when it could
not start (no credentials, no task) and 130 when interrupted.

- `-p -` reads the task from standard input. Standard input is read only when asked for like this.
- `-c -p TASK` sends TASK as the next message of the most recent session in this directory, and
  `--resume ID -p TASK` of a given one. The session keeps its provider; `--model` and `--effort` apply to this run.
- Nobody is asked whether to trust the folder, so a folder you have not trusted runs without its `AGENTS.md` and
  project skills, and stderr says so when it has them.
- A task or message that is a slash command of the kind that is a message (your own, a trusted project's, a
  skill, `/init`, `/review`) is sent as the text it stands for, as in the terminal. Freehand's own commands
  (`/model`, `/undo`, ...) are interactive only.

With `--json`, stdout carries one JSON object per line instead:

| `type` | Fields | When |
|---|---|---|
| `session` | `schema`, `id`, `path`, `version`, `resumed` | first |
| `model_call` | `turn` | before each request to the model |
| `text`, `reasoning` | `delta` | as the reply or a reasoning summary streams |
| `tool_start` | `name`, `args` | before a tool runs |
| `tool_end` | `name`, `result` | after it |
| `context_edit` | counts before and after, `when` | the model (or you) edited the transcript |
| `compaction_start`, `compaction`, `compaction_failed` | token estimates, archive path or error | optional auto-compaction |
| `retry` | `reason`, `status`, `wait_s`, `attempt` | a failed model call is tried again (its streamed text is sent again) |
| `result` | `status`, `summary`, `session`, `model`, `usage` | last |

An interrupted run ends with `status: interrupted` and exit code 130. For a startup failure after argument
parsing, `result` has `status: error`, `summary` and `error_code` instead of model and usage fields. It includes
`session` only if the stream started with a `session` event. Otherwise `result` is the only event. For example,
`session_not_found` means no session matched, `session_not_unique` means several did, and `session_busy` means
another process is using the session.

`schema` is 1. It goes up when an event changes its meaning or loses a field; new events and new fields do not
change it, so ignore what you do not know.

## Sub-agents

`freehand delegate` starts one fresh headless session for a brief and prints only that session's final report.
It is a command the model may choose to run through `bash`; it is not a new tool or a fixed workflow. A child
gets its own context window, transcript, journal and trace, so the parent keeps only the brief it sent and the
report it receives.

```bash
freehand delegate --service deepseek --model deepseek-v4.1-flash < brief.md
freehand delegate --worktree --branch fix-tests --max-turns 60 --json < brief.md
freehand delegate --resume <child-session> "Run the failing test and report back."
```

- Without a positional TASK, or with `-`, the brief is read from standard input; `--brief FILE` reads it from a file.
  Give the child everything it needs: goal, relevant paths, constraints, tests, and the report you want back. It
  does not receive the parent transcript.
- The child gets the normal first-message context block for its working directory: its `AGENTS.md` and project
  skills only when that folder is trusted, the user's instructions, available skills and MCP server names.
- `--workdir DIR` sets the child's working directory (the current directory by default). `--worktree` creates a
  fresh Git worktree of the current repository on `--branch NAME` (default `subagent-<timestamp>-xxxx`) and runs
  there; the main checkout is untouched and the result names the worktree path and branch for review.
- `--resume SESSION` sends a follow-up to an existing child session; it keeps that session's provider and working
  directory. `--model` and `--effort` can still change for that run.
- `--service NAME` uses a `freehand login` preset, such as `deepseek`, `openrouter` or `gemini`; `--model`,
  `--provider`, `--api-base` and `--api-key-env` set the child's model API explicitly, so the main model can call a
  different provider from its own.
- `--max-turns` (default 100; `0` means no limit), `--max-cost-usd` and `--timeout` (default 1800 seconds; `0`
  means no limit) bound one child. A child cannot delegate further unless `subagent_max_depth` in settings is raised
  above its default of 1.
- `--env-inherit core` limits the variables visible to the child's commands to the usual core set (and excludes
  secrets); `none` leaves them empty. The default uses your `shell_environment_policy`. This filters the child's
  command environment, not its access to the account.
- Standard output carries the child's final report; standard error carries one line with its status, model, usage,
  session id, and any worktree. `--json` instead prints one JSON object on standard output with `ok`, `status`,
  `summary`, `session`, `model`, `usage`, `workdir`, `worktree` and `exit_code`. The exit status is 0 when the child
  finished normally, 1 when it stopped with an error or hit its turn/cost limit, 2 when the delegation could not
  start, 124 on timeout, and 130 when interrupted.

The child runs as your account. Freehand has no sandbox: `--workdir`, `--worktree` and `--env-inherit` scope the
usual place and environment of the work, but they are not security boundaries. For untrusted code or a hard sandbox,
run the whole top-level session in a container or VM.

The full child conversation stays in its own session, inspectable with `freehand sessions --all` and
`freehand trace <session>`. The child's `session.json` records the parent session id. A model running a long
delegation should pass a `timeout_s` to its `bash` call that covers `--timeout`; otherwise the bash tool may kill
the delegating command first.

## Trust and permissions

Freehand has no sandbox and does not ask before a command runs. Every command the model runs, and every MCP server it
calls, does whatever your account can do: read and write any of your files, use the network, push with your git
credentials. That is by design: you draw the boundary around Freehand, not inside it. For a repository or a task
you do not trust, run Freehand in a container or a VM ([container.md](container.md) has a ready setup).

The first interactive start in a folder asks whether you trust it; the answer is kept per repository under `projects`
in `~/.freehand/config.json`. Trust decides one thing: whether the folder's `AGENTS.md` (or `CLAUDE.md`) and its
project skills (`.agents/skills/`, `.freehand/skills/`) go into the first message of a session. A folder you have
not trusted cannot add instructions to the model that way. It does not limit what commands can do.

What still keeps a mistake small:

- **Undo.** `/undo` and rewinding restore the working directory's files from per-turn snapshots (below). They do not
  undo anything outside it, anything a command sent over the network, or a `git push`.
- **Environment.** `shell_environment_policy` in `config.json` keeps variables out of commands, for example
  `{"ignore_default_excludes": false}` to leave out every `*KEY*`, `*SECRET*` and `*TOKEN*` variable
  ([config.md](config.md)).
- **Hooks.** A `pre_bash` hook in `config.json` sees every command first and can refuse it, which is where a policy
  of your own goes (for example, no `git push`).

See the [security model](security.md).

## Undo

Before each of your messages the files are snapshotted into a private repository for the folder, shared by its
sessions, in `~/.freehand/snapshots/` (in a git repository it reads the project's own objects instead of copying
them, and never writes to your repository, index or branches); `/undo` restores them, one turn at a time. Files your `.gitignore` excludes are not
snapshotted, nor are files over 1 MB (data, media, archives) or folders that can be made again (`node_modules`,
`.venv`, `venv`, `__pycache__`, tool caches); a file left out once stays out for the session. The snapshot is taken
while the model is first called, so it does not hold the model up; the model's first command waits for it. Undo
is off when the working directory is your home directory.

## Files

| Path | Contents |
|---|---|
| `~/.freehand/auth.json` | credentials (mode 0600): the ChatGPT sign-in and saved API keys |
| `~/.freehand/config.json` | your settings: every key is in [config.md](config.md) |
| `~/.freehand/AGENTS.md` | your own instructions for every session |
| `~/.agents/skills/`, `~/.freehand/skills/` | your skills |
| `~/.freehand/sessions/` | one directory per session: transcript, journal, call trace, its list of snapshots |
| `~/.freehand/snapshots/` | one repository per folder worked in, holding the snapshots of all its sessions |
| `~/.freehand/models.json` | cached model list and context windows |

## Updates

At the start of an interactive terminal session, at most once a day, Freehand asks PyPI in the background for the
latest release. When there is a newer one, the next session opens with a line that says so:

```
Freehand 0.2.1 is available: freehand update
```

Nothing is installed until you run `freehand update`. `"update_check": false` in `~/.freehand/config.json`, or
`FREEHAND_NO_UPDATE_CHECK=1`, turns the check and the line off. Headless runs (`freehand -p`) and source checkouts never
check, and a repository cannot change the setting.

## Long commands and the prompt cache

While a command runs, Freehand can refresh the Anthropic prompt cache rather than pay to rewrite the conversation
when its five-minute lifetime ends. By default it repeats the last cached request every 240 seconds from request
start, with `max_tokens: 0`. It never generates a reply or sends refreshes while waiting for you.

Each refresh is a paid request. Reported usage counts toward the session total and is logged as `cache_keepalive`
in `log/journal.jsonl`. Freehand skips refreshes when prices are unknown or the cache has already expired, and
stops refreshing that request on a miss or error. It also stops if the next read would use up the savings or exceed
`max_cost_usd`. Set `cache_keepalive_s` to `0` or `null` to turn it off, or `cache_keepalive_max` to limit refreshes
per command.

## Prices

The cost shown to you and to the model comes from a built-in table of list prices
(`PRICING` in [`runtime/agent.py`](../src/freehand/runtime/agent.py), with the date each block was read). Providers
change prices; when the table is out of date, set `pricing_per_token` in a session's `config.json`. A model the table
does not know shows no cost rather than a wrong one. With a ChatGPT sign-in the figure is what the tokens would cost
at API prices, not what you are charged.

## Steering a running response

A message you send while the model works normally waits for its next step: after the command it is running, before
it is called again. With the GPT-6 family at OpenAI (a ChatGPT sign-in or an OpenAI API key), the interactive
session and the browser instead use the Responses API's WebSocket mode and send the message into the response the
model is writing (`response.steer`). The service lets the model finish the item it is on (a paragraph of its reply,
a thought, a tool call) and continues in a new response that has your message, so the model changes course without
first finishing what it was doing. A response that ends in a command is not continued by the service.

When a message arrives while a long bash command is running, the interactive session and the browser move that
command to the background and return a short "still running" result to the model, so your message is answered at
once while the command keeps running. The command keeps its timeout and its output file; when it finishes, its
real result is delivered back into the same turn and session and the model carries on. A short command that
finishes before the handoff returns normally, with your message after its output. `"mid_tool_steering": false` in
`config.json` turns this off; headless runs never use it. `"mid_turn_steering": false` turns off the live
response steering above (`true` turns it on for a gateway that supports it); headless runs never use it.

### Questions from the model

In the terminal, browser and desktop app the model can call `request_user_input` with up to three questions.
By default the tool returns immediately so independent work can continue. Answer above the message input, or
press F2 in the terminal. Choose an option or type your own answer. The reply goes to the model like a steering
message, or starts a new turn if it has already finished. With `wait: true` the tool instead waits for your answer
or an explicit skip. A regular message never counts as an answer. No option is selected on your behalf.

Pending questions survive switching conversations or reloading the browser while the same service is running.
Stopping the turn dismisses them. Questions are not permission checks: commands still run without approval.
Headless runs and ACP clients do not receive this tool.

### Local images in an edited transcript

An explicit image attachment in a user message can point to a local image, for example a `file:///tmp/shot.png`
URL or a path relative to the session's working directory. Freehand reads only regular PNG, JPEG, GIF or WebP
files under the working directory, the session's `images` folder or the system temporary directories. The limit
is 20 MB or a smaller configured `image_max_bytes`. Plain text paths and tool arguments do not attach files.

When Freehand takes up a local attachment, the image is copied to `image-blobs/` in that session. The transcript
keeps a short content reference. Each request sends the saved image, even if the original file later changes or
is deleted. Add the path again to show a newer screenshot. If a local file cannot be used, a text note replaces
only that attachment. Keep `image-blobs/` with the transcript when moving a session; forks copy it automatically.

### Optional fixed-threshold context compaction

By default, the model decides what to keep by editing its own transcript. To summarize once now, run `/compact` in the
terminal or the browser's command menu; it works even when automatic summaries are off and keeps the usual recent
window. To enable automatic rolling summaries,
open **Settings → Context** in the browser or desktop app: turn on **Summarize automatically**, set where it
starts (a token threshold), and choose how much recent context to keep. Save for new conversations, or for the current conversation and
new defaults. A running turn finishes before the setting changes. Turning it off restores model-managed behavior
for future requests; existing summaries remain. While it is off, a last-resort fallback still summarizes once
if the context would no longer fit the model's window. See [configuration](config.md#optional-context-compaction) for
JSON settings, per-model overrides, archives, token estimates and the information that summaries may lose.
