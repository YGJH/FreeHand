# Goal runner

The goal runner is built into Freehand's `/goal` module as `freehand goal runner`; `python -m freehand.goal_runner
run` takes the same options. It runs a Freehand `/goal` spec as a parallel research loop. Each worker starts fresh
`freehand delegate --json` attempts in an isolated copy of the project, scores candidates out of band with `freehand
goal score`, keeps a shared best artifact snapshot, records attempts in a ledger, rotates directions, retires failing
workers and speaks the runner status/control protocol that `freehand goal run` supervises. Standard library only,
Python 3.10+.

## Usage

```bash
freehand goal runner \
  --spec goal-spec.json --project . \
  --workers 2 --max-attempts 20 --hours 8 \
  --model gpt-6.3-astra --effort high --provider openai-responses
```

The command is a foreground coordinator. Detach it yourself (`nohup ... >/dev/null 2>&1 &`) or let Freehand start it
through the spec `runner.command` (set `attach_only: true` in the runner block when the runner starts itself).
It prints one line per attempt and a final summary to stdout and errors to stderr. Exit codes: `0` for a normal
coordinator exit (achieved, stopped or interrupted), `2` for invalid options, spec or paths, `1` for an unexpected
coordinator error.

| Option | Default | Meaning |
| --- | --- | --- |
| `--spec PATH` | required | Goal spec JSON, relative to `--project` |
| `--project DIR` | `.` | Project directory |
| `--workers N` | `2` | Parallel worker threads |
| `--max-attempts N` | spec `budget.max_rounds`, else `0` | Attempt cap; `0` unlimited; ignored under `ignore_budgets` |
| `--hours H` | unlimited | Wall-clock budget; stops with reason `time_budget` |
| `--resume` | off | Resume a run: keep `attempts/`, `best/`, ledger and git worktrees; skip baseline |
| `--direction-offset N` | `0` | Direction rotation offset |
| `--max-turns N` | `40` | `freehand delegate --max-turns` |
| `--attempt-cost-usd X` | `0.5` | Per-attempt cost cap and reservation in USD |
| `--attempt-timeout S` | `900` | Delegate timeout; outer process timeout is `S + 60` |
| `--freehand CMD` | `$FREEHAND_CMD` or `freehand` | Freehand command, split with shell quoting |
| `--env-inherit POLICY` | `core` | Delegate `--env-inherit`: `all`, `core` or `none` |
| `--model`, `--effort`, `--provider`, `--api-base`, `--api-key-env`, `--service` | unset | Delegate flags |
| `--heartbeat-s S` | `2` | Status heartbeat interval |
| `--retry-delay-s S` | `2` | Delay after a delegate failure before the worker tries again |
| `--retire-after N` | `3` | Consecutive delegate failures before a worker retires |

## Spec runner block

A goal spec v2 can describe the runner for Freehand supervision. Paths are relative to the project and must stay
inside it. `command` is Freehand's own launch command; `ledger_file` is read by the built-in goal runner
(Freehand ignores the extra key).

```json
{
  "version": 2,
  "objective": "Raise the research metric",
  "brief": "researcher.md",
  "success": {
    "evaluate": "python3 eval.py",
    "metric_key": "score",
    "direction": "max",
    "artifact": "artifact.txt",
    "target": 0.95,
    "min_delta": 1e-3,
    "timeout_s": 60
  },
  "budget": {
    "max_rounds": 40,
    "max_cost_usd": 5.0,
    "deadline": "2027-01-01T00:00:00Z",
    "max_wall_clock_s": 28800
  },
  "directions": ["Analyze the bottleneck.", "Try a new approach."],
  "rules": ["Do not talk to other competitors."],
  "autonomy": {"until_achieved": true, "ignore_budgets": true},
  "versioning": {"git": true, "branch_prefix": "goal/", "push": false},
  "runner": {
    "command": "freehand goal runner --spec goal/spec.json --project . --workers 2 --hours 8",
    "status_file": "research/status.json",
    "control_file": "research/control.json",
    "pid_file": "research/runner.pid",
    "log_file": "research/runner.log",
    "ledger_file": "research/ledger.jsonl"
  }
}
```

## Paths and files

Defaults for the optional `runner` block fields:

- `status_file`: `research/status.json`
- `control_file`: `research/control.json`
- `pid_file`: `research/runner.pid` (`{"pid": ..., "pgid": ... (POSIX), "started_at": ...}`)
- `log_file`: `research/runner.log` (Freehand appends the runner command's output there)
- `ledger_file`: `research/ledger.jsonl`

Run directories live next to the status file:

- `attempts/000/`: baseline evaluation (`record.json`, `eval.json`, copied artifact)
- `attempts/NNN/`: `work/` (isolated project copy, or a git worktree when `versioning.git` is true), `brief.md`,
  `record.json`, `eval.json`
- `best/<artifact filename>`: latest kept artifact snapshot; its path relative to the project is recorded in the
  status `best.artifact.copy` field (for example `research/best/artifact.txt`)
- `git/repo.git`: dedicated local bare git repository used for per-attempt versioning (default
  `research/git/repo.git`)

A fresh start removes old `attempts/`, `best/`, the ledger file and (when `versioning.git` is true) `git/`, then
writes a new initial status and pid file.
The control file is preserved. With `--resume` the coordinator keeps `attempts/`, `best/` and `ledger.jsonl`, loads
valid ledger rows (ignoring malformed lines), preserves the prior `run_id` and status metrics (`rounds`, `best`,
`last_eval`, `no_progress_rounds`, `spend` with `reserved_usd` reset to `0`) when `status.json` is valid JSON, and
continues attempt numbering after the highest numeric attempt id. Missing or invalid status is reconstructed from
ledger rows with decision `keep`/`baseline` plus the best snapshot; worker failure counters start fresh and seen
fingerprints still come from the ledger for `duplicate_of`. A resumed run does not rerun baseline `000` when
`attempts/000/record.json` or a baseline ledger row exists, and the control file is only defaulted when missing.

## Local git versioning

Top-level optional spec block:

```json
"versioning": {"git": true, "branch_prefix": "goal/", "push": false}
```

Defaults are `git: true`, `branch_prefix: "goal/"` and `push: false`. `git` and `push` must be booleans;
`push: true` is rejected with exit code 2 because the orchestrator is strictly local-only, and `branch_prefix`
must be a safe git branch prefix (letters, digits, `.`, `_`, `-`, `/`; no leading `-` or `/`, no `..`, no `//`,
no trailing `/` except the default `goal/`). Unknown keys are ignored.

With `versioning.git` true the runner keeps a dedicated bare repo at `research/git/repo.git` with no remotes and
never pushes. On a fresh run it snapshots the project (skipping `.git`, heavy dirs and run-owned paths), commits the
baseline with local identity `Goal Runner <goal-runner@local>` and sets branches:

- `goal/baseline`: baseline snapshot commit (branch prefix applied to `baseline`)
- `goal/best`: current best commit; starts at `goal/baseline`
- `goal/attempt-NNN`: one branch per attempt, created as a git worktree at `attempts/NNN/work` from the `goal/best`
  commit at preparation time. The worktree replaces the directory copy and the best artifact overwrite.

After the delegate finishes (success, failure, timeout or abort) the runner commits all worktree changes on the
attempt branch with an allow-empty commit (`goal attempt NNN: <decision|failed|aborted>`), and records the head
commit, parent commit and a sanitized short diffstat in the attempt's `git` metadata. Keeping an attempt moves
`goal/best` to that attempt's commit; discarded or invalid attempts keep their branch and commit but leave
`goal/best` unchanged. Attempt worktrees are kept after exit for inspection; a fresh start removes `git/` with the
old attempts.

Inspect the local history from the project directory:

```bash
git --git-dir research/git/repo.git branch -a
git --git-dir research/git/repo.git log --all --oneline --decorate
git --git-dir research/git/repo.git worktree list
git -C research/attempts/001/work diff <parent>..HEAD
```

The repository has no configured remotes and the runner never pushes. The project's own `.git` directory,
branches and index are never read as the run's repository or modified; snapshot copies skip `.git`. With
`--resume` the existing repo, branches, commits and worktrees are preserved and new attempts branch from the
current `goal/best` commit while numbering continues; if the repo is missing or corrupt on resume it is
re-initialized from a fresh project snapshot and a warning is recorded in status. Set `versioning.git: false` to
keep the legacy directory-copy behavior with no repo or git metadata.

## Rules and autonomy

`rules` defaults to `["Do not talk to other competitors."]`. When the spec sets `rules`, it must be a list of
non-empty strings; the default rule is appended when no rule already matches it ignoring case and a trailing
period. Every attempt brief includes a `## Rules` section listing the rules, so the no-competitor rule is always
present.

`autonomy.until_achieved` is a boolean defaulting to `false`. `autonomy.ignore_budgets` is a boolean defaulting
to `until_achieved` when omitted or null. When `ignore_budgets` is true, the orchestrator ignores the spec
`budget.max_rounds` (defaulting `--max-attempts` to `0`), `budget.max_cost_usd`, `budget.deadline` and
`budget.max_wall_clock_s`, so the run keeps going until the target is reached unless the user stops it. An explicit
CLI `--max-attempts` or `--hours` is still a user control and still caps the run. Set `ignore_budgets: false` to
honor the spec budgets. The control file (`pause`, `stop`, `advice`), signal interruption, `all_workers_failed`
and reaching the success target keep behaving the same in every mode.

## Spec budget fields

`budget` accepts:

- `max_rounds`: positive integer attempt cap, unless `--max-attempts` overrides it or `autonomy.ignore_budgets`
is true.
- `max_cost_usd`: finite number `>= 0` or null. Admission closes with reason `max_cost_usd` when
  `delegates_usd + reserved_usd + orchestrator_usd >= max_cost_usd`, or when adding the next
  `attempt_cost_usd` reservation would exceed it (`committed + attempt_cost_usd > max_cost_usd`). An attempt whose
  reservation alone exceeds the remaining budget is never admitted.
- `max_wall_clock_s`: positive finite seconds or null; counted from coordinator start_time (or resume start).
- `deadline`: epoch number or ISO-8601 string (UTC, offset, or trailing `Z`) or null; absolute stop time with reason
  `deadline`.

Invalid budget fields fail at the CLI/spec boundary with exit code `2`. Effective time deadline is the minimum of
`--hours` (`start_time + hours * 3600`, reason `time_budget`), `max_wall_clock_s` (`start_time + seconds`, reason
`time_budget`) and `deadline` (epoch, reason `deadline`). Budget and deadline checks run under the coordinator lock
on admission, on worker wakeups (including while paused) and from the heartbeat loop, so a deadline reached while
idle still closes admission; in-flight attempts finish, then the final status is `stopped` with that message.
`max_no_progress_rounds` is not enforced internally: the coordinator reports `no_progress_rounds` in status and the
core Freehand supervisor applies its own no-progress policy.

## Status and control protocol

Status is written atomically (temp file + `os.replace`) by the coordinator, its worker threads and a heartbeat
thread that keeps `heartbeat_at` fresh during delegate calls and scoring. The final status is written after the
heartbeat stops. Fields:

```json
{
  "version": 1,
  "run_id": "20261227T234130-a1b2c3",
  "status": "running|paused|stopping|stopped|needs_human|achieved|error",
  "phase": "idle|attempting|evaluating|waiting",
  "updated_at": 0.0,
  "heartbeat_at": 0.0,
  "rounds": {"attempts_started": 0, "attempts_completed": 0, "attempts_failed": 0},
  "best": {
    "metric": 0.9, "round": 1, "attempt": "001", "fingerprint": "...",
    "artifact": {"path": "artifact.txt", "sha256": "...", "size": 12,
                 "copy": "research/best/artifact.txt"},
    "validated": true, "at": 0.0
  },
  "last_eval": {"valid": true, "metric": 0.9, "decision": "keep", "error": null, "round": 1},
  "no_progress_rounds": 0,
  "spend": {"delegates_usd": 0.0, "orchestrator_usd": 0.0, "reserved_usd": 0.0, "unknown_cost": false},
  "active_children": [{"attempt": "001", "worker": 0, "pid": 1234, "started_at": 0.0}],
  "message": "",
  "last_error": null,
  "ledger_file": "research/ledger.jsonl",
  "achieved_by": null,
  "git": {"repo": "research/git/repo.git", "baseline": "<sha>",
          "best": {"branch": "goal/best", "commit": "<sha>"}}
}
```

`best.git` carries `{"repo", "branch", "commit", "attempt_branch"}` when versioning is enabled. Every ledger row
and `record.json` also includes `"git"` with `repo`, `branch`, `commit`, `parent`, `diffstat` and optional
`changed_files` (or `error` if a git step failed); baseline rows use branch `goal/baseline`, attempts use
`goal/attempt-NNN`.

The control file is created with defaults only when missing and is never rewritten or clobbered by the runner:

```json
{"version": 1, "revision": 0, "pause": false, "stop": false, "reason": null, "advice": []}
```

- `stop: true` stops all work, terminates active child process groups and ends with `status: "stopped"` and
  `message` set to the control `reason` (for example `off`) or `control_stop` when no reason is present.
- `pause: true` sets `status: "paused"`, `phase: "waiting"` and holds new admissions until pause clears or stop
  arrives. In-flight delegates finish and are recorded; clearing pause returns to `status: "running"`.
- `reason` and `revision` are preserved and read-only here; core supervision updates them.
- `advice` strings are included in each attempt brief.
- `research` is an optional goal-supervisor packet `{"generation": N, "ids": [...], "lines": [...]}`. When its
  generation is newer than the status `research_generation_seen` value, the built-in brief includes the
  untrusted research lines once and the worker acknowledges the generation in `status.json`; core supervision
  then advances the research runner cursor and clears the packet.

Final stopped `message` values: `max_attempts`, `max_cost_usd`, `time_budget`, `deadline`, `control_stop` (or the
control reason such as `off`), `all_workers_failed`, `interrupted`, or `error`. When several stop reasons coincide,
final message precedence is `achieved` > `interrupted`/control stop > `all_workers_failed` > `max_attempts` >
`max_cost_usd` > `deadline`/`time_budget`. Reaching the success target sets `status: "achieved"`,
`achieved_by: "check"` and a `target reached: ...` message. `phase` is `attempting` while workers run,
`evaluating` while a score command runs, `waiting` while paused and `idle` at the end.

## Loop behavior

1. **Baseline `000`:** runs `freehand goal score --spec <abs spec> --cwd <project> --attempt-dir <run>/attempts/000
   --json`, records `record.json`, `eval.json` and a ledger entry with decision `baseline` or `invalid`, sets the
   best snapshot at round 0 when valid and continues even if invalid. The baseline does not count toward
   `attempts_completed`.
2. **Admission:** under one lock each worker checks stop/pause, `max_attempts`, the cost budget and the effective
   time deadline, then takes the next `NNN` id, records the current best as parent, rotates
   `directions[(worker + direction_offset + seq - 1) % len(directions)]` (four generic directions when the spec
   has none), increments `attempts_started`, reserves `attempt_cost_usd` in `spend.reserved_usd` and adds an
   `active_children` entry. A budget or deadline hit closes admission with its reason without stopping in-flight
   attempts.
3. **Work copy and brief:** with `versioning.git` false, copies the project into `attempts/NNN/work`, skipping
   `.git`, `.venv`, `venv`, `node_modules`, `__pycache__`, `.freehand`, `.state` and the run's
   status/control/pid/log/ledger/attempts/best/git paths, then overwrites the artifact with the best snapshot when
   one exists. With git versioning enabled it instead creates a `goal/attempt-NNN` worktree from `goal/best` at
   `attempts/NNN/work`. `brief.md` carries the objective,
   spec brief text, attempt/worker/round, artifact, metric/direction/target, current best, last 4 sanitized ledger
   entries, rotated direction, control advice, a `## Rules` section with the spec rules (always including the
   no-competitor default), and instructions to edit only this workdir, finish the artifact, not claim a score and
   return a concise report (`Attempt: NNN` and `Worker: N` lines are included).
4. **Delegate:** runs `freehand delegate --json --workdir ... --max-turns ... --max-cost-usd ... --timeout ...
   --env-inherit ... --brief ...` plus model/provider flags in a new process group, enforcing an outer timeout of
   `attempt_timeout + 60` and killing the process group on timeout or stop. It parses the last `subagent_result`
   JSON object on stdout. Cost is the numeric `usage.cost_usd` when present, else 0; failures without usage mark
   `spend.unknown_cost`. A delegate failure increments `attempts_failed` and the worker's consecutive failure
   count (retiring at `retire_after`), then sleeps `retry_delay_s`. A successful delegate resets that worker's
   failure count even when the candidate evaluates invalid.
5. **Score and select:** scores with `freehand goal score --spec <abs spec> --cwd <work> --attempt-dir <abs
   attempt dir> --json` (outer timeout `attempt_timeout + 60`), writes `eval.json`, commits the attempt worktree
   when versioning is enabled, and keeps a valid metric only when it beats the current best by at least `min_delta`
   in the spec direction (or when there is no best yet; equal metrics never count). Ledger entries record attempt,
   round, worker, parent, direction, decision (`keep|discard|invalid`), valid, metric, error, raw metric delta,
   fingerprint, `duplicate_of` from earlier ledger fingerprints, `best_improved`, artifact path/sha256, delegate
   session/status/cost/summary (sanitized), elapsed seconds, timestamp and `git` metadata. `record.json` mirrors
   the entry with the evaluation artifact metadata.
6. **Target and stop:** a kept valid metric reaching `success.target` (`>=` for max, `<=` for min) sets
   `achieved` with `achieved_by: "check"`, stops admission, terminates other children and joins workers. Max
   attempts and spec/CLI budgets close admission and let in-flight attempts finish (`max_attempts`, `max_cost_usd`,
   `deadline`, `time_budget`); an ignored spec budget under `autonomy.ignore_budgets` is skipped, while an explicit
   `--max-attempts` or `--hours` still closes admission. Control stop and SIGINT/SIGTERM terminate active process
   groups (`control_stop`/reason or `interrupted`). When every worker retires the run stops with
   `all_workers_failed`.

## Limitations

- Without `--resume` each start wipes `attempts/`, `best/` and the ledger; a resumed run reconstructs missing
  status from ledger rows and the best snapshot but cannot recover unrecorded spend or in-flight delegates.
- One artifact path per spec is snapshotted into `best/`; a spec without `artifact` still scores by workspace
  fingerprint but has no best snapshot to seed work copies.
- The orchestrator itself does not run the spec `final` block; a reached target sets `achieved_by: "check"`.
  When Freehand supervises the runner, the core supervisor runs the one-shot final gate against the best
  snapshot on achieved status; when running standalone, run `freehand goal final SESSION` after attaching.
- Cost budgets are enforced against recorded delegate spend and reservations when `autonomy.ignore_budgets` is
  false; delegate costs marked unknown are tracked in `spend.unknown_cost` rather than estimated. When
  `ignore_budgets` is true, spec cost, deadline, wall-clock and round budgets are ignored and quota control stays
  with the user. `max_no_progress_rounds` remains core-supervisor driven.
- Project copies skip heavy directories but copy everything else for every attempt; with git versioning the
  worktree still materializes a full checkout of the parent best commit for each attempt, and git setup failures
  exit 2 while a per-attempt commit failure is recorded in `git.error` and does not stop scoring.
- Freehand has no sandbox; `--workdir` and `--env-inherit` scope work and environment but still run as the user.
- No third-party dependencies; Python 3.10+ standard library only.

## Tests

From the repository root:

```bash
uv run pyflakes src tests .github/scripts
uv run pytest -q tests/test_goal_orchestrator.py
```

The orchestrator tests are offline and use temp projects with a fake `freehand` executable. They invoke the built-in
`freehand goal runner` command (`python -m freehand.goal_runner run`) from the repository source tree. The fake
delegates a real `freehand goal score` call when it can find one through `REAL_FREEHAND`, the Freehand repo's
`.venv/bin/freehand` (`FREEHAND_REPO`, default the repository root), or `freehand` on PATH, and
otherwise falls back to a minimal local scorer implementing the same JSON result shape.
