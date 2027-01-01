#!/usr/bin/env python3
"""Parallel worker orchestrator for Freehand `/goal` specs, built into the package.

Run it with `freehand goal runner --spec ... --project . ...` or `python -m freehand.goal_runner run ...`.
It runs fresh `freehand delegate --json` attempts driven by a goal spec, scores each candidate out of band with
`freehand goal score`, keeps a shared best snapshot, records a ledger, rotates directions, retires failing
workers and speaks the /goal runner status/control protocol. Standard library only, Python 3.10+.
"""
from __future__ import annotations

from freehand.goal import _metric_improved
from freehand.promptfiles import render_prompt
import argparse
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

DEFAULT_RULE = "Do not talk to other competitors."
DEFAULT_DIRECTIONS = [
    "Measure or analyze the current best to find the main bottleneck.",
    "Change one meaningful component of the artifact to address that bottleneck.",
    "Try a broader variation or a new approach likely to improve the metric.",
    "Verify and clean up the best approach, re-checking edge cases and robustness.",
]
IGNORE_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".freehand", ".state"}
EFFORT_CHOICES = {"none", "low", "medium", "high", "xhigh", "max"}
ENV_INHERIT_CHOICES = {"all", "core", "none"}
DEFAULT_CONTROL = {"version": 1, "revision": 0, "pause": False, "stop": False, "reason": None, "advice": []}
BRIEF_TEXT_LIMIT = 4000
DEFAULT_BRANCH_PREFIX = "goal/"
BRANCH_PREFIX_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


class RunnerError(ValueError):
    """A bad CLI option, spec or project path: reported to stderr with exit code 2."""


# ---- small utilities -----------------------------------------------------------------------------------------

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def parse_deadline(raw: Any) -> float | None:
    """Parse a spec deadline: an epoch number or an ISO-8601 string (UTC or offset, `Z` accepted)."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise RunnerError("budget.deadline must be an epoch number or ISO-8601 string or null.")
    if isinstance(raw, (int, float)):
        if not _is_number(raw):
            raise RunnerError("budget.deadline must be a finite epoch number or ISO-8601 string or null.")
        return float(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise RunnerError("budget.deadline must be an epoch number or ISO-8601 string or null.")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            raise RunnerError("budget.deadline must be an epoch number or ISO-8601 string or null.") from None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    raise RunnerError("budget.deadline must be an epoch number or ISO-8601 string or null.")


def validate_branch_prefix(prefix: Any) -> str:
    """Validate a spec versioning.branch_prefix; raise RunnerError on unsafe values."""
    if not isinstance(prefix, str) or not prefix:
        raise RunnerError("versioning.branch_prefix must be a non-empty string.")
    if not BRANCH_PREFIX_RE.fullmatch(prefix):
        raise RunnerError(
            "versioning.branch_prefix may contain only letters, digits, '.', '_', '-', and '/'.")
    if prefix.startswith(("-", "/")) or ".." in prefix or "//" in prefix:
        raise RunnerError("versioning.branch_prefix is not a safe git branch prefix.")
    if prefix.endswith("/") and prefix != DEFAULT_BRANCH_PREFIX:
        raise RunnerError("versioning.branch_prefix must not end with '/'.")
    parts = prefix.split("/")
    if any(part.startswith(".") or part.endswith(".lock") for part in parts if part):
        raise RunnerError("versioning.branch_prefix is not a safe git branch prefix.")
    return prefix


def _rule_key(text: str) -> str:
    return text.strip().rstrip(".").lower()


def parse_rules(raw: Any) -> list[str]:
    if raw is None:
        return [DEFAULT_RULE]
    if not isinstance(raw, list):
        raise RunnerError("spec rules must be a list of non-empty strings or null.")
    rules: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise RunnerError(f"spec rules[{index}] must be a non-empty string.")
        rules.append(item.strip())
    if not any(_rule_key(rule) == _rule_key(DEFAULT_RULE) for rule in rules):
        rules.append(DEFAULT_RULE)
    return rules


def parse_autonomy(raw: Any) -> dict[str, bool]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise RunnerError("spec autonomy must be an object or null.")
    until_achieved = raw.get("until_achieved", False)
    if not isinstance(until_achieved, bool):
        raise RunnerError("spec autonomy.until_achieved must be true or false.")
    ignore_raw = raw.get("ignore_budgets")
    if ignore_raw is None:
        ignore_budgets = until_achieved
    elif not isinstance(ignore_raw, bool):
        raise RunnerError("spec autonomy.ignore_budgets must be true or false.")
    else:
        ignore_budgets = ignore_raw
    return {"until_achieved": until_achieved, "ignore_budgets": ignore_budgets}


def parse_versioning(raw: Any) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise RunnerError("spec versioning must be an object or null.")
    git_enabled = raw.get("git", True)
    if not isinstance(git_enabled, bool):
        raise RunnerError("versioning.git must be a boolean.")
    push = raw.get("push", False)
    if not isinstance(push, bool):
        raise RunnerError("versioning.push must be a boolean.")
    if push:
        raise RunnerError("versioning.push=true is not supported; the goal runner is local-only.")
    branch_prefix = validate_branch_prefix(raw.get("branch_prefix", DEFAULT_BRANCH_PREFIX))
    return {"git": git_enabled, "branch_prefix": branch_prefix, "push": False}


def _fmt_num(value: float) -> str:
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return repr(number)


def sanitize_inline(value: Any, limit: int = 500) -> str:
    """One-line, control-character-free text capped at limit characters."""
    text = "" if value is None else str(value)
    cleaned = "".join(ch if (ch == " " or (ord(ch) >= 32 and ord(ch) != 127)) else " " for ch in text)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[: max(0, limit - 3)] + "..."
    return cleaned


def sanitize_block(value: Any, limit: int) -> str:
    """Multi-line text with control characters other than tab/newline removed."""
    text = "" if value is None else str(value)
    cleaned = "".join(ch if ch in ("\n", "\t") or (ord(ch) >= 32 and ord(ch) != 127) else " " for ch in text)
    if len(cleaned) > limit:
        cleaned = cleaned[: max(0, limit - 3)] + "..."
    return cleaned


def sanitize_entry(value: Any) -> Any:
    """Recursively sanitize a ledger/record structure for JSONL storage and briefs."""
    if isinstance(value, dict):
        return {str(k): sanitize_entry(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_entry(v) for v in value]
    if isinstance(value, str):
        return sanitize_inline(value, 600)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def ensure_control_file(path: Path) -> None:
    """Create the default control file only if absent; never overwrite an existing one."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(DEFAULT_CONTROL, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
        except OSError:
            if not path.exists():
                os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def read_control(path: Path) -> dict[str, Any]:
    control = dict(DEFAULT_CONTROL)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return control
    if isinstance(data, dict):
        control.update(data)
    if not isinstance(control.get("advice"), list):
        control["advice"] = []
    return control


def parse_last_json_object(text: str, *, type_filter: str | None = None) -> dict[str, Any] | None:
    """Return the last JSON object in text, optionally requiring its `type` field."""
    if not text:
        return None
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict) and (type_filter is None or obj.get("type") == type_filter):
            return obj
    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    index = text.find("{")
    while index != -1:
        try:
            obj, end = decoder.raw_decode(text, index)
        except ValueError:
            index = text.find("{", index + 1)
            continue
        if isinstance(obj, dict) and (type_filter is None or obj.get("type") == type_filter):
            found = obj
        index = text.find("{", end)
    return found


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_project(project: Path, dest: Path, ignore_paths: Iterable[Path]) -> None:
    """Copy the project tree into a fresh attempt work directory, skipping heavy and run-owned paths."""
    project = Path(project).resolve()
    dest = Path(dest)
    ignore = {Path(os.path.abspath(str(p))) for p in ignore_paths}
    ignore.add(Path(os.path.abspath(str(dest))))
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(project, topdown=True, followlinks=False):
        root_p = Path(root)
        kept: list[str] = []
        for name in dirs:
            full = root_p / name
            if name in IGNORE_DIRS or Path(os.path.abspath(str(full))) in ignore:
                continue
            kept.append(name)
        dirs[:] = kept
        rel_root = root_p.relative_to(project)
        target_root = dest if rel_root == Path(".") else dest / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for name in files:
            full = root_p / name
            if Path(os.path.abspath(str(full))) in ignore:
                continue
            try:
                mode = os.stat(full).st_mode
            except OSError:
                continue
            if not stat.S_ISREG(mode):
                continue
            try:
                shutil.copy2(full, target_root / name)
            except OSError:
                continue


def snapshot_best(work: Path, artifact_rel: str, best_dir: Path) -> Path | None:
    src = Path(work) / artifact_rel
    if not src.is_file():
        return None
    best_dir.mkdir(parents=True, exist_ok=True)
    name = Path(artifact_rel).name
    dest = best_dir / name
    tmp = dest.with_name(f".{name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
        return dest
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return None


def _resolve_inside(project: Path, raw: Any, field_name: str) -> tuple[Path, str]:
    if not isinstance(raw, str) or not raw.strip():
        raise RunnerError(f"{field_name} must be a non-empty relative path inside the project.")
    candidate = Path(raw.strip())
    if candidate.is_absolute():
        raise RunnerError(f"{field_name} must be a relative path inside the project.")
    resolved = (project / candidate).resolve()
    try:
        rel = resolved.relative_to(project)
    except ValueError:
        raise RunnerError(f"{field_name} must stay inside the project.") from None
    return resolved, rel.as_posix()


# ---- spec and CLI configuration ------------------------------------------------------------------------------

@dataclass
class RunnerConfig:
    project: Path
    spec_path: Path
    objective: str
    brief_text: str
    artifact: str | None
    metric_key: str
    direction: str
    target: float | None
    min_delta: float
    directions: list[str]
    rules: list[str]
    ignore_budgets: bool
    max_rounds_spec: int | None
    max_cost_usd: float | None
    deadline: float | None
    max_wall_clock_s: float | None
    resume: bool
    status_file: Path
    control_file: Path
    pid_file: Path
    log_file: Path
    ledger_file: Path
    ledger_rel: str
    workers: int
    max_attempts: int
    hours: float | None
    direction_offset: int
    max_turns: int
    attempt_cost_usd: float
    attempt_timeout: float
    freehand_argv: list[str]
    env_inherit: str
    model: str | None
    effort: str | None
    provider: str | None
    api_base: str | None
    api_key_env: str | None
    service: str | None
    heartbeat_s: float
    retry_delay_s: float
    retire_after: int
    versioning_git: bool
    versioning_branch_prefix: str

    @property
    def run_dir(self) -> Path:
        return self.status_file.parent

    @property
    def attempts_dir(self) -> Path:
        return self.run_dir / "attempts"

    @property
    def best_dir(self) -> Path:
        return self.run_dir / "best"

    @property
    def git_dir(self) -> Path:
        return self.run_dir / "git"

    @property
    def git_repo(self) -> Path:
        return self.git_dir / "repo.git"


def load_spec_data(spec_arg: str, project: Path) -> dict[str, Any]:
    spec_path = Path(spec_arg)
    if not spec_path.is_absolute():
        spec_path = project / spec_path
    spec_path = spec_path.resolve()
    if not spec_path.is_file():
        raise RunnerError(f"Cannot read goal spec: {spec_arg}")
    try:
        raw = json.loads(spec_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RunnerError(f"Cannot read goal spec {spec_arg}: {exc}") from None
    except ValueError:
        raise RunnerError("Goal spec is not valid JSON.") from None
    if not isinstance(raw, dict):
        raise RunnerError("Goal spec must be a JSON object.")
    version = raw.get("version")
    if isinstance(version, bool) or version != 2:
        raise RunnerError("Goal spec version must be 2.")
    objective = raw.get("objective")
    if not isinstance(objective, str) or not objective.strip():
        raise RunnerError("spec objective must be a non-empty string.")
    success = raw.get("success")
    if not isinstance(success, dict):
        raise RunnerError("spec success must be an object.")
    evaluate = success.get("evaluate")
    if not isinstance(evaluate, str) or not evaluate.strip():
        raise RunnerError("success.evaluate must be a non-empty string.")
    metric_key = success.get("metric_key")
    if not isinstance(metric_key, str) or not metric_key.strip():
        raise RunnerError("success.metric_key must be a non-empty string.")
    direction = success.get("direction")
    if direction not in ("max", "min"):
        raise RunnerError("success.direction must be 'max' or 'min'.")
    artifact: str | None = None
    if success.get("artifact") is not None:
        _, artifact = _resolve_inside(project, success.get("artifact"), "success.artifact")
    min_delta_raw = success.get("min_delta", 1e-9)
    if not _is_number(min_delta_raw) or float(min_delta_raw) < 0:
        raise RunnerError("success.min_delta must be a finite number >= 0.")
    target_raw = success.get("target")
    if target_raw is not None and not _is_number(target_raw):
        raise RunnerError("success.target must be a finite number or null.")
    brief_text = ""
    if raw.get("brief") is not None:
        brief_path, _ = _resolve_inside(project, raw.get("brief"), "brief")
        if not brief_path.is_file():
            raise RunnerError(f"brief does not exist: {raw.get('brief')}")
        try:
            brief_text = brief_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise RunnerError(f"Cannot read brief {raw.get('brief')}: {exc}") from None
    budget = raw.get("budget")
    if budget is None:
        budget = {}
    if not isinstance(budget, dict):
        raise RunnerError("spec budget must be an object or null.")
    max_rounds = budget.get("max_rounds")
    if max_rounds is not None:
        if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1:
            raise RunnerError("budget.max_rounds must be a positive integer or null.")
    max_cost_raw = budget.get("max_cost_usd")
    if max_cost_raw is not None:
        if not _is_number(max_cost_raw) or float(max_cost_raw) < 0:
            raise RunnerError("budget.max_cost_usd must be a finite number >= 0 or null.")
        max_cost_usd: float | None = float(max_cost_raw)
    else:
        max_cost_usd = None
    max_wall_clock_raw = budget.get("max_wall_clock_s")
    if max_wall_clock_raw is not None:
        if not _is_number(max_wall_clock_raw) or float(max_wall_clock_raw) <= 0:
            raise RunnerError("budget.max_wall_clock_s must be a positive finite number or null.")
        max_wall_clock_s: float | None = float(max_wall_clock_raw)
    else:
        max_wall_clock_s = None
    deadline = parse_deadline(budget.get("deadline"))
    directions_raw = raw.get("directions")
    if directions_raw is None:
        directions = list(DEFAULT_DIRECTIONS)
    else:
        if not isinstance(directions_raw, list) or not directions_raw:
            raise RunnerError("directions must be a non-empty list of strings.")
        directions = []
        for index, item in enumerate(directions_raw):
            if not isinstance(item, str) or not item.strip():
                raise RunnerError(f"directions[{index}] must be a non-empty string.")
            directions.append(item.strip())
    runner_raw = raw.get("runner")
    if runner_raw is None:
        runner_raw = {}
    if not isinstance(runner_raw, dict):
        raise RunnerError("spec runner must be an object or null.")
    paths: dict[str, tuple[Path, str]] = {}
    defaults = {
        "status_file": "research/status.json",
        "control_file": "research/control.json",
        "pid_file": "research/runner.pid",
        "log_file": "research/runner.log",
        "ledger_file": "research/ledger.jsonl",
    }
    for key, default in defaults.items():
        raw_value = runner_raw.get(key, default)
        paths[key] = _resolve_inside(project, raw_value, f"runner.{key}")
    rules = parse_rules(raw.get("rules"))
    autonomy = parse_autonomy(raw.get("autonomy"))
    versioning = parse_versioning(raw.get("versioning"))
    return {
        "spec_path": spec_path,
        "objective": objective.strip(),
        "brief_text": brief_text,
        "artifact": artifact,
        "metric_key": metric_key.strip(),
        "direction": str(direction),
        "target": None if target_raw is None else float(target_raw),
        "min_delta": float(min_delta_raw),
        "directions": directions,
        "rules": rules,
        "autonomy": autonomy,
        "max_rounds": max_rounds,
        "max_cost_usd": max_cost_usd,
        "deadline": deadline,
        "max_wall_clock_s": max_wall_clock_s,
        "paths": paths,
        "versioning": versioning,
    }


@dataclass
class _Context:
    cfg: RunnerConfig
    run_id: str = ""
    start_time: float = 0.0
    heartbeat_at: float = 0.0
    status: dict[str, Any] = field(default_factory=dict)
    ledger_entries: list[dict[str, Any]] = field(default_factory=list)
    reservations: dict[str, float] = field(default_factory=dict)
    procs: dict[str, subprocess.Popen[str]] = field(default_factory=dict)
    next_seq: int = 1
    active_delegates: int = 0
    active_evals: int = 0
    paused: bool = False
    pause_event: threading.Event = field(default_factory=threading.Event)
    stop_event: threading.Event = field(default_factory=threading.Event)
    admission_closed: bool = False
    stop_reason: str | None = None
    stop_started: bool = False
    achieved: bool = False
    retired_count: int = 0
    final: bool = False
    final_written: bool = False
    signal_received: bool = False
    first_kill_mono: float | None = None
    coord_error: str | None = None
    baseline_done: bool = False
    git_baseline_commit: str | None = None
    git_resume_warning: str | None = None


class GoalRunner:
    def __init__(self, cfg: RunnerConfig) -> None:
        self.cfg = cfg
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.print_lock = threading.Lock()
        self.ctx = _Context(cfg=cfg)
        self.ctx.run_id = self._new_run_id()
        self.hb_stop = threading.Event()
        self.hb_thread: threading.Thread | None = None
        self.worker_threads: list[threading.Thread] = []
        self._old_handlers: dict[int, Any] = {}
        self.git_lock = threading.Lock()

    # ---- setup -------------------------------------------------------------------------------------------

    @staticmethod
    def _new_run_id() -> str:
        stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
        return f"{stamp}-{os.urandom(3).hex()}"

    def _default_status(self, run_id: str, now: float) -> dict[str, Any]:
        return {
            "version": 1,
            "run_id": run_id,
            "status": "running",
            "phase": "idle",
            "updated_at": now,
            "heartbeat_at": now,
            "rounds": {"attempts_started": 0, "attempts_completed": 0, "attempts_failed": 0},
            "best": None,
            "last_eval": None,
            "no_progress_rounds": 0,
            "spend": {"delegates_usd": 0.0, "orchestrator_usd": 0.0, "reserved_usd": 0.0,
                      "unknown_cost": False},
            "active_children": [],
            "message": "",
            "last_error": None,
            "ledger_file": self.cfg.ledger_rel,
            "achieved_by": None,
        }

    def _load_ledger_entries(self) -> list[dict[str, Any]]:
        try:
            text = self.cfg.ledger_file.read_text(encoding="utf-8")
        except OSError:
            return []
        entries: list[dict[str, Any]] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
        return entries

    @staticmethod
    def _attempt_number(entry: dict[str, Any]) -> int | None:
        raw = entry.get("attempt")
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str) and raw.strip().isdigit():
            return int(raw.strip())
        return None

    def _next_seq_from_state(self) -> int:
        max_id: int | None = None
        for entry in self.ctx.ledger_entries:
            number = self._attempt_number(entry)
            if number is not None:
                max_id = number if max_id is None else max(max_id, number)
        try:
            children = list(self.cfg.attempts_dir.iterdir())
        except OSError:
            children = []
        for child in children:
            name = child.name
            if child.is_dir() and name.isdigit():
                number = int(name)
                max_id = number if max_id is None else max(max_id, number)
        return 1 if max_id is None else max(1, max_id + 1)

    def _baseline_exists(self) -> bool:
        if (self.cfg.attempts_dir / "000" / "record.json").is_file():
            return True
        return any(self._attempt_number(entry) == 0 for entry in self.ctx.ledger_entries)

    def _reconstruct_best(self, entries: list[dict[str, Any]], now: float) -> dict[str, Any] | None:
        cfg = self.cfg
        candidates = [
            row for row in entries
            if row.get("decision") in ("keep", "baseline")
            and row.get("valid") is True and _is_number(row.get("metric"))
        ]
        if not candidates:
            return None

        def rank(row: dict[str, Any]) -> float:
            metric = float(row["metric"])
            return metric if cfg.direction == "max" else -metric

        best_row = candidates[0]
        for row in candidates[1:]:
            if rank(row) >= rank(best_row):
                best_row = row
        artifact_rel = best_row.get("artifact_path") or cfg.artifact
        artifact_meta: dict[str, Any] | None = None
        if artifact_rel:
            rel_text = str(artifact_rel)
            snapshot = cfg.best_dir / Path(rel_text).name
            sha = best_row.get("artifact_sha256")
            size = None
            copy_rel = None
            if snapshot.is_file():
                copy_rel = self._rel_to_project(snapshot)
                try:
                    size = snapshot.stat().st_size
                    if not sha:
                        sha = sha256_file(snapshot)
                except OSError:
                    pass
            artifact_meta = {"path": rel_text, "sha256": sha, "size": size, "copy": copy_rel}
        at = best_row.get("at")
        round_raw = best_row.get("round")
        round_no = int(round_raw) if _is_number(round_raw) else 0
        best = {
            "metric": float(best_row["metric"]),
            "round": round_no,
            "attempt": str(best_row.get("attempt")),
            "fingerprint": best_row.get("fingerprint"),
            "artifact": artifact_meta,
            "validated": True,
            "at": float(at) if _is_number(at) else now,
        }
        row_git = best_row.get("git") if isinstance(best_row.get("git"), dict) else None
        if self.cfg.versioning_git and row_git and isinstance(row_git.get("commit"), str):
            attempt_branch = row_git.get("branch")
            if not isinstance(attempt_branch, str) or not attempt_branch:
                attempt_branch = (self._baseline_branch() if best_row.get("decision") == "baseline"
                                  else None)
            best["git"] = {
                "repo": row_git.get("repo") or self._git_repo_rel(),
                "branch": self._best_branch(),
                "commit": row_git["commit"],
                "attempt_branch": attempt_branch,
            }
        return best

    def _reconstruct_status_from_ledger(self, status: dict[str, Any], now: float) -> None:
        no_progress = 0
        last_eval: dict[str, Any] | None = None
        for row in self.ctx.ledger_entries:
            number = self._attempt_number(row)
            if number is None:
                continue
            decision = row.get("decision")
            valid = row.get("valid") is True and _is_number(row.get("metric"))
            metric = float(row["metric"]) if valid else None
            error = row.get("error")
            last_eval = {"valid": valid, "metric": metric, "decision": decision or "invalid",
                         "error": sanitize_inline(error, 500) if error else None,
                         "round": int(row.get("round") or 0)}
            if number == 0:
                no_progress = 0
                continue
            status["rounds"]["attempts_started"] += 1
            delegate = row.get("delegate") if isinstance(row.get("delegate"), dict) else {}
            cost = delegate.get("cost_usd")
            if _is_number(cost):
                status["spend"]["delegates_usd"] = round(
                    status["spend"]["delegates_usd"] + float(cost), 6)
            error_text = str(error or "")
            delegate_status = delegate.get("status")
            failed = (decision == "invalid" and (
                error_text.startswith("aborted:")
                or delegate_status in ("error", "timeout", "aborted", None)))
            if failed:
                status["rounds"]["attempts_failed"] += 1
            else:
                status["rounds"]["attempts_completed"] += 1
            if row.get("best_improved") is True:
                no_progress = 0
            else:
                no_progress += 1
        status["best"] = self._reconstruct_best(self.ctx.ledger_entries, now)
        status["last_eval"] = last_eval
        status["no_progress_rounds"] = no_progress

    def _resume_status(self, now: float) -> dict[str, Any]:
        cfg = self.cfg
        ctx = self.ctx
        prior: dict[str, Any] | None = None
        try:
            parsed = json.loads(cfg.status_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                prior = parsed
        except (OSError, ValueError):
            prior = None
        prior_run_id = prior.get("run_id") if prior else None
        if isinstance(prior_run_id, str) and prior_run_id.strip():
            ctx.run_id = prior_run_id.strip()
        status = self._default_status(ctx.run_id, now)
        if prior is not None:
            rounds = prior.get("rounds")
            if isinstance(rounds, dict):
                for key in ("attempts_started", "attempts_completed", "attempts_failed"):
                    value = rounds.get(key)
                    if _is_number(value) and float(value) >= 0:
                        status["rounds"][key] = int(value)
            best = prior.get("best")
            status["best"] = best if isinstance(best, dict) else None
            last_eval = prior.get("last_eval")
            status["last_eval"] = last_eval if isinstance(last_eval, dict) else None
            no_progress = prior.get("no_progress_rounds")
            if _is_number(no_progress) and float(no_progress) >= 0:
                status["no_progress_rounds"] = int(no_progress)
            spend = prior.get("spend")
            if isinstance(spend, dict):
                for key in ("delegates_usd", "orchestrator_usd"):
                    value = spend.get(key)
                    if _is_number(value) and float(value) >= 0:
                        status["spend"][key] = float(value)
                status["spend"]["unknown_cost"] = bool(spend.get("unknown_cost"))
            if status["best"] is None:
                status["best"] = self._reconstruct_best(ctx.ledger_entries, now)
        else:
            self._reconstruct_status_from_ledger(status, now)
        status["run_id"] = ctx.run_id
        status["status"] = "running"
        status["phase"] = "idle"
        status["updated_at"] = now
        status["heartbeat_at"] = now
        status["active_children"] = []
        status["message"] = ""
        status["last_error"] = None
        status["ledger_file"] = cfg.ledger_rel
        status["achieved_by"] = None
        status["spend"]["reserved_usd"] = 0.0
        return status

    def _prepare(self) -> None:
        cfg = self.cfg
        ctx = self.ctx
        now = time.time()
        ctx.start_time = now
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        if not cfg.resume:
            if cfg.attempts_dir.exists():
                shutil.rmtree(cfg.attempts_dir)
            if cfg.best_dir.exists():
                shutil.rmtree(cfg.best_dir)
            if cfg.versioning_git and cfg.git_dir.exists():
                shutil.rmtree(cfg.git_dir)
            try:
                if cfg.ledger_file.exists():
                    cfg.ledger_file.unlink()
            except OSError:
                pass
        cfg.attempts_dir.mkdir(parents=True, exist_ok=True)
        ensure_control_file(cfg.control_file)
        pid_record: dict[str, Any] = {"pid": os.getpid(), "started_at": now}
        if os.name != "nt":
            try:
                pid_record["pgid"] = os.getpgrp()
            except OSError:
                pid_record["pgid"] = os.getpid()
        atomic_write_json(cfg.pid_file, pid_record)
        if cfg.resume:
            ctx.ledger_entries = self._load_ledger_entries()
            ctx.next_seq = self._next_seq_from_state()
            ctx.baseline_done = self._baseline_exists()
            ctx.status = self._resume_status(now)
            if cfg.versioning_git:
                self._resume_git_setup()
        else:
            ctx.status = self._default_status(ctx.run_id, now)
            if cfg.versioning_git:
                self._init_fresh_git()
        ctx.heartbeat_at = now
        atomic_write_json(cfg.status_file, ctx.status)
        self.hb_thread = threading.Thread(target=self._heartbeat_loop, name="goal-runner-heartbeat",
                                          daemon=True)
        self.hb_thread.start()
        self._install_signal_handlers()

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def handler(_signum: int, _frame: Any) -> None:
            self.ctx.signal_received = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._old_handlers[sig] = signal.signal(sig, handler)
            except (ValueError, OSError):
                pass

    def _restore_signal_handlers(self) -> None:
        for sig, old in self._old_handlers.items():
            try:
                signal.signal(sig, old)
            except (ValueError, OSError):
                pass
        self._old_handlers.clear()

    def _heartbeat_loop(self) -> None:
        interval = max(0.05, self.cfg.heartbeat_s)
        while not self.hb_stop.wait(interval):
            with self.cond:
                if self.ctx.final_written:
                    break
                now = time.time()
                self.ctx.status["heartbeat_at"] = now
                self.ctx.heartbeat_at = now
                self._enforce_budget_locked()
                try:
                    atomic_write_json(self.cfg.status_file, self.ctx.status)
                except OSError:
                    pass

    # ---- status/control/spend helpers (call under cond) ---------------------------------------------------

    def _touch_locked(self) -> None:
        now = time.time()
        self.ctx.status["updated_at"] = now
        self.ctx.status["heartbeat_at"] = now
        self.ctx.heartbeat_at = now

    def _write_status_locked(self) -> None:
        atomic_write_json(self.cfg.status_file, self.ctx.status)

    def _recompute_phase_locked(self) -> None:
        ctx = self.ctx
        if ctx.final:
            phase = "idle"
        elif ctx.paused:
            phase = "waiting"
        elif ctx.active_evals > 0:
            phase = "evaluating"
        else:
            phase = "attempting"
        ctx.status["phase"] = phase

    def _refresh_spend_locked(self) -> None:
        spend = self.ctx.status["spend"]
        spend["reserved_usd"] = round(float(sum(self.ctx.reservations.values())), 6)

    def _first_fingerprint_locked(self, fingerprint: str | None) -> str | None:
        if not fingerprint:
            return None
        for row in self.ctx.ledger_entries:
            if row.get("fingerprint") == fingerprint and row.get("attempt"):
                return str(row["attempt"])
        return None

    def _append_ledger_locked(self, entry: dict[str, Any]) -> None:
        path = self.cfg.ledger_file
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        prefix = ""
        try:
            if path.stat().st_size > 0:
                with open(path, "rb") as check:
                    check.seek(-1, os.SEEK_END)
                    if check.read(1) != b"\n":
                        prefix = "\n"
        except OSError:
            prefix = ""
        with open(path, "a", encoding="utf-8") as handle:
            if prefix:
                handle.write(prefix)
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def _write_record_locked(self, attempt_dir: Path, entry: dict[str, Any], eval_result: Any = None,
                             eval_file: str | None = None) -> None:
        record = dict(entry)
        record["artifact"] = (eval_result or {}).get("artifact") if isinstance(eval_result, dict) else None
        record["eval_file"] = eval_file
        try:
            atomic_write_json(attempt_dir / "record.json", record)
        except OSError:
            pass

    def _rel_to_project(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.cfg.project).as_posix()
        except ValueError:
            return os.path.relpath(str(path), str(self.cfg.project))

    # ---- local-only git versioning -----------------------------------------------------------------------

    def _git_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"
        env["GIT_PAGER"] = "cat"
        env["PAGER"] = "cat"
        env["LC_ALL"] = "C"
        return env

    def _run_git(self, args: list[str], *, work_dir: Path | None = None,
                 work_tree: Path | None = None, use_git_dir: bool = True,
                 identity: bool = False, check: bool = True,
                 cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        cmd = ["git", "--no-pager"]
        if work_dir is not None:
            cmd += ["-C", str(work_dir)]
        if use_git_dir and work_dir is None:
            cmd.append(f"--git-dir={self.cfg.git_repo}")
        if work_tree is not None:
            cmd.append(f"--work-tree={work_tree}")
        if identity:
            cmd += ["-c", "user.name=Goal Runner", "-c", "user.email=goal-runner@local",
                    "-c", "commit.gpgsign=false"]
        cmd += args
        try:
            proc = subprocess.run(cmd, cwd=str(cwd or self.cfg.project), env=self._git_env(),
                                  capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                  timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            if check:
                raise RunnerError(f"git command failed: {exc}") from None
            return subprocess.CompletedProcess(cmd, 1, "", str(exc))
        if check and proc.returncode != 0:
            detail = sanitize_inline(proc.stderr or proc.stdout or "", 300)
            raise RunnerError(f"git command failed ({proc.returncode}): {detail}")
        return proc

    def _git_repo_rel(self) -> str:
        return self._rel_to_project(self.cfg.git_repo)

    def _git_ref_commit(self, branch: str) -> str | None:
        proc = self._run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], check=False)
        if proc.returncode != 0:
            return None
        sha = proc.stdout.strip()
        return sha or None

    def _baseline_branch(self) -> str:
        return self.cfg.versioning_branch_prefix + "baseline"

    def _best_branch(self) -> str:
        return self.cfg.versioning_branch_prefix + "best"

    def _best_git_meta(self, attempt_branch: str, commit: str | None) -> dict[str, Any]:
        return {
            "repo": self._git_repo_rel(),
            "branch": self._best_branch(),
            "commit": commit,
            "attempt_branch": attempt_branch,
        }

    def _status_git_info(self, baseline_sha: str | None = None) -> dict[str, Any]:
        if baseline_sha is None:
            baseline_sha = self.ctx.git_baseline_commit or self._git_ref_commit(self._baseline_branch())
        best_sha = self._git_ref_commit(self._best_branch()) or baseline_sha
        return {
            "repo": self._git_repo_rel(),
            "baseline": baseline_sha,
            "best": {"branch": self._best_branch(), "commit": best_sha},
        }

    def _sync_status_git_locked(self) -> None:
        if self.cfg.versioning_git:
            self.ctx.status["git"] = self._status_git_info()

    def _init_git_repo_from_snapshot(self) -> str:
        cfg = self.cfg
        cfg.git_dir.mkdir(parents=True, exist_ok=True)
        snapshot = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=str(cfg.git_dir)))
        ignore_paths = [
            cfg.status_file, cfg.control_file, cfg.pid_file, cfg.log_file, cfg.ledger_file,
            cfg.attempts_dir, cfg.best_dir, cfg.git_dir,
        ]
        try:
            copy_project(cfg.project, snapshot, ignore_paths)
            self._run_git(["init", "--bare", "--quiet", str(cfg.git_repo)], use_git_dir=False)
            self._run_git(["symbolic-ref", "HEAD", f"refs/heads/{self._baseline_branch()}"])
            self._run_git(["add", "-A"], work_tree=snapshot)
            self._run_git(["commit", "--allow-empty", "--quiet", "-m", "goal baseline"],
                          work_tree=snapshot, identity=True)
            baseline_sha = self._git_ref_commit(self._baseline_branch())
            if not baseline_sha:
                raise RunnerError("git baseline commit missing after repository initialization.")
            self._run_git(["update-ref", f"refs/heads/{self._best_branch()}", baseline_sha])
            self._run_git(["symbolic-ref", "HEAD", f"refs/heads/{self._best_branch()}"])
            return baseline_sha
        finally:
            shutil.rmtree(snapshot, ignore_errors=True)

    def _init_fresh_git(self) -> None:
        cfg = self.cfg
        if cfg.git_dir.exists():
            shutil.rmtree(cfg.git_dir)
        baseline_sha = self._init_git_repo_from_snapshot()
        self.ctx.git_baseline_commit = baseline_sha
        self.ctx.status["git"] = self._status_git_info(baseline_sha)

    def _ledger_git_branch_for_attempt(self, attempt: Any) -> str | None:
        for row in self.ctx.ledger_entries:
            if str(row.get("attempt")) == str(attempt):
                row_git = row.get("git")
                if isinstance(row_git, dict) and isinstance(row_git.get("branch"), str):
                    return row_git["branch"]
        return None

    def _resume_git_setup(self) -> None:
        cfg = self.cfg
        ctx = self.ctx
        valid = cfg.git_repo.is_dir()
        if valid:
            valid = self._run_git(["rev-parse", "--git-dir"], check=False).returncode == 0
        baseline_sha = self._git_ref_commit(self._baseline_branch()) if valid else None
        best_sha = self._git_ref_commit(self._best_branch()) if valid else None
        best = ctx.status.get("best") if isinstance(ctx.status.get("best"), dict) else None
        if not valid or not baseline_sha:
            warning = "git repo missing or corrupt on resume; re-initialized baseline from project"
            if cfg.git_dir.exists():
                shutil.rmtree(cfg.git_dir)
            baseline_sha = self._init_git_repo_from_snapshot()
            best_sha = baseline_sha
            ctx.git_resume_warning = warning
            ctx.git_baseline_commit = baseline_sha
            ctx.status["git"] = self._status_git_info(baseline_sha)
            ctx.status["git"]["warning"] = warning
            ctx.status["last_error"] = warning
            if isinstance(best, dict):
                best["git"] = self._best_git_meta(self._baseline_branch(), baseline_sha)
            return
        if not best_sha:
            self._run_git(["update-ref", f"refs/heads/{self._best_branch()}", baseline_sha])
            best_sha = baseline_sha
        ctx.git_baseline_commit = baseline_sha
        ctx.status["git"] = self._status_git_info(baseline_sha)
        if isinstance(best, dict):
            existing = best.get("git") if isinstance(best.get("git"), dict) else {}
            attempt_branch = existing.get("attempt_branch")
            if not isinstance(attempt_branch, str) or not attempt_branch:
                attempt_branch = (self._ledger_git_branch_for_attempt(best.get("attempt"))
                                  or self._baseline_branch())
            best["git"] = self._best_git_meta(attempt_branch, best_sha)

    def _finalize_git_attempt(self, info: dict[str, Any], label: str) -> dict[str, Any] | None:
        cfg = self.cfg
        if not cfg.versioning_git:
            return info.get("git")
        git_info = info.get("git")
        if not isinstance(git_info, dict):
            branch = cfg.versioning_branch_prefix + "attempt-" + info["attempt"]
            git_info = {"repo": self._git_repo_rel(), "branch": branch, "commit": None,
                        "parent": None, "diffstat": ""}
            info["git"] = git_info
        work = info["work"]
        branch = git_info.get("branch")
        worktree_ok = ((work / ".git").exists() and isinstance(branch, str) and bool(branch)
                       and bool(self._git_ref_commit(branch)))
        if not worktree_ok:
            if not git_info.get("error"):
                git_info["error"] = "attempt worktree or branch missing; no commit recorded"
            return git_info
        parent = git_info.get("parent")
        try:
            with self.git_lock:
                add = self._run_git(["add", "-A"], work_dir=work, check=False)
                if add.returncode != 0:
                    raise RunnerError(f"git add failed: {sanitize_inline(add.stderr, 200)}")
                message = f"goal attempt {info['attempt']}: {sanitize_inline(label, 80)}"
                commit = self._run_git(["commit", "--allow-empty", "-q", "-m", message],
                                       work_dir=work, identity=True, check=False)
                if commit.returncode != 0:
                    raise RunnerError(f"git commit failed: {sanitize_inline(commit.stderr, 200)}")
                head = self._run_git(["rev-parse", "HEAD"], work_dir=work, check=False)
                if head.returncode != 0 or not head.stdout.strip():
                    raise RunnerError("git rev-parse HEAD failed after commit")
                commit_sha = head.stdout.strip()
                diffstat = ""
                changed_files: list[str] = []
                if isinstance(parent, str) and parent:
                    ds = self._run_git(["diff", "--stat", f"{parent}..HEAD"], work_dir=work, check=False)
                    if ds.returncode == 0:
                        diffstat = sanitize_inline(ds.stdout, 500)
                    names = self._run_git(["diff", "--name-only", f"{parent}..HEAD"], work_dir=work,
                                          check=False)
                    if names.returncode == 0:
                        changed_files = [sanitize_inline(line, 200)
                                         for line in names.stdout.splitlines() if line.strip()][:50]
            git_info.update({"commit": commit_sha, "diffstat": diffstat})
            if changed_files:
                git_info["changed_files"] = changed_files
        except Exception as exc:  # noqa: BLE001 -- a git failure must not lose candidate scoring
            error = sanitize_inline(str(exc), 300)
            git_info["commit"] = None
            git_info["error"] = error
            print(f"goal_runner: warning: attempt {info['attempt']} {error}", file=sys.stderr, flush=True)
        return git_info

    def _move_best_branch(self, commit_sha: str) -> str | None:
        try:
            with self.git_lock:
                self._run_git(["update-ref", f"refs/heads/{self._best_branch()}", commit_sha])
            return None
        except RunnerError as exc:
            error = sanitize_inline(f"git best branch update failed: {exc}", 300)
            print(f"goal_runner: warning: {error}", file=sys.stderr, flush=True)
            return error


    # ---- control ------------------------------------------------------------------------------------------

    def _read_control_file(self) -> dict[str, Any]:
        return read_control(self.cfg.control_file)

    def _poll_control_locked(self) -> dict[str, Any]:
        ctx = self.ctx
        control = self._read_control_file()
        if control.get("stop") is True and not ctx.stop_started and not ctx.achieved:
            reason = sanitize_inline(control.get("reason") or "", 100) or "control_stop"
            self._start_immediate_stop_locked(reason)
        pause = control.get("pause") is True
        terminal = ctx.stop_event.is_set() or ctx.admission_closed or ctx.achieved or ctx.final
        if pause and not ctx.paused:
            ctx.paused = True
            ctx.pause_event.set()
            if not terminal:
                ctx.status["status"] = "paused"
                ctx.status["message"] = "paused"
            self._recompute_phase_locked()
            self._touch_locked()
            self._write_status_locked()
            self.cond.notify_all()
        elif not pause and ctx.paused:
            ctx.paused = False
            ctx.pause_event.clear()
            if not terminal:
                ctx.status["status"] = "running"
                if ctx.status.get("message") == "paused":
                    ctx.status["message"] = ""
            self._recompute_phase_locked()
            self._touch_locked()
            self._write_status_locked()
            self.cond.notify_all()
        return control

    def _start_immediate_stop_locked(self, reason: str) -> None:
        ctx = self.ctx
        if ctx.achieved or ctx.stop_started:
            return
        ctx.stop_started = True
        ctx.stop_reason = reason
        ctx.stop_event.set()
        ctx.admission_closed = True
        ctx.paused = False
        ctx.pause_event.clear()
        ctx.status["status"] = "stopping"
        ctx.status["message"] = reason
        self._recompute_phase_locked()
        self._touch_locked()
        self._write_status_locked()
        self.cond.notify_all()
        self._signal_procs_locked(signal.SIGTERM)

    def _close_admission_locked(self, reason: str) -> None:
        ctx = self.ctx
        if ctx.admission_closed or ctx.achieved:
            return
        ctx.admission_closed = True
        if ctx.stop_reason is None:
            ctx.stop_reason = reason
        ctx.status["status"] = "stopping"
        ctx.status["message"] = reason
        self._touch_locked()
        self._write_status_locked()
        self.cond.notify_all()

    def _signal_procs_locked(self, sig: int) -> None:
        for proc in list(self.ctx.procs.values()):
            if proc.poll() is not None:
                continue
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(proc.pid), sig)
                else:
                    proc.terminate() if sig == signal.SIGTERM else proc.kill()
            except (OSError, ProcessLookupError, ValueError):
                try:
                    proc.terminate()
                except (OSError, ValueError):
                    pass

    # ---- subprocess execution ----------------------------------------------------------------------------

    def _freehand_argv(self) -> list[str]:
        return list(self.cfg.freehand_argv)

    def _score_argv(self, cwd: Path, attempt_dir: Path) -> list[str]:
        return self._freehand_argv() + [
            "goal", "score", "--spec", str(self.cfg.spec_path), "--cwd", str(cwd),
            "--attempt-dir", str(attempt_dir), "--json",
        ]

    def _delegate_argv(self, work: Path, brief: Path) -> list[str]:
        cfg = self.cfg
        argv = self._freehand_argv() + [
            "delegate", "--json", "--workdir", str(work), "--prompt-mode", "goal",
            "--max-turns", str(cfg.max_turns), "--max-cost-usd", _fmt_num(cfg.attempt_cost_usd),
            "--timeout", _fmt_num(cfg.attempt_timeout), "--env-inherit", cfg.env_inherit,
            "--brief", str(brief),
        ]
        if cfg.model:
            argv += ["--model", cfg.model]
        if cfg.effort:
            argv += ["--effort", cfg.effort]
        if cfg.provider:
            argv += ["--provider", cfg.provider]
        if cfg.api_base:
            argv += ["--api-base", cfg.api_base]
        if cfg.api_key_env:
            argv += ["--api-key-env", cfg.api_key_env]
        if cfg.service:
            argv += ["--service", cfg.service]
        return argv

    def _kill_proc(self, proc: subprocess.Popen[str], grace: float = 3.0) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            else:
                proc.terminate()
        except (OSError, ProcessLookupError, ValueError):
            try:
                proc.terminate()
            except (OSError, ValueError):
                pass
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            except (OSError, ProcessLookupError, ValueError):
                try:
                    proc.kill()
                except (OSError, ValueError):
                    pass

    def _run_capture(self, argv: list[str], *, cwd: Path, timeout: float, proc_key: str | None,
                     active_attempt: str | None = None) -> dict[str, Any]:
        ctx = self.ctx
        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            return {"returncode": None, "stdout": "", "stderr": "", "timed_out": False, "aborted": False,
                    "spawn_error": str(exc), "elapsed_s": time.monotonic() - started}
        if proc_key is not None:
            with self.cond:
                ctx.procs[proc_key] = proc
                if active_attempt is not None:
                    for child in ctx.status["active_children"]:
                        if child.get("attempt") == active_attempt:
                            child["pid"] = proc.pid
                    self._touch_locked()
                    self._write_status_locked()
        stdout = ""
        stderr = ""
        timed_out = False
        aborted = False
        returncode: int | None = None
        try:
            while True:
                try:
                    stdout, stderr = proc.communicate(timeout=0.1)
                    returncode = proc.returncode
                    break
                except subprocess.TimeoutExpired:
                    if ctx.signal_received or ctx.stop_event.is_set():
                        aborted = True
                        self._kill_proc(proc)
                        try:
                            stdout, stderr = proc.communicate(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            stdout, stderr = proc.communicate()
                        returncode = proc.returncode
                        break
                    if time.monotonic() - started > timeout:
                        timed_out = True
                        self._kill_proc(proc)
                        try:
                            stdout, stderr = proc.communicate(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            stdout, stderr = proc.communicate()
                        returncode = proc.returncode
                        break
        finally:
            if proc_key is not None:
                with self.cond:
                    if ctx.procs.get(proc_key) is proc:
                        ctx.procs.pop(proc_key, None)
        return {"returncode": returncode, "stdout": stdout or "", "stderr": stderr or "",
                "timed_out": timed_out, "aborted": aborted, "spawn_error": None,
                "elapsed_s": time.monotonic() - started}

    # ---- baseline ----------------------------------------------------------------------------------------

    def _normalize_eval(self, res: dict[str, Any]) -> dict[str, Any]:
        if res.get("spawn_error"):
            return {"valid": False, "metric": None, "error": f"cannot run freehand: {res['spawn_error']}",
                    "fingerprint": None, "artifact": None}
        if res.get("timed_out"):
            return {"valid": False, "metric": None, "error": "score command timed out",
                    "fingerprint": None, "artifact": None}
        parsed = parse_last_json_object(res.get("stdout") or "")
        if not isinstance(parsed, dict) or "valid" not in parsed:
            detail = sanitize_inline(res.get("stderr") or res.get("stdout") or "", 400)
            message = f"score command failed (exit {res.get('returncode')})"
            if detail:
                message += f": {detail}"
            return {"valid": False, "metric": None, "error": message, "fingerprint": None, "artifact": None}
        ev = dict(parsed)
        valid = ev.get("valid") is True
        metric = ev.get("metric")
        if not valid:
            ev["valid"] = False
            ev["metric"] = None
            ev["error"] = sanitize_inline(ev.get("error") or "evaluation invalid", 500)
        elif not _is_number(metric):
            ev["valid"] = False
            ev["metric"] = None
            ev["error"] = sanitize_inline(ev.get("error") or "metric missing or not numeric", 500)
        else:
            ev["metric"] = float(metric)
            if self.cfg.artifact:
                artifact = ev.get("artifact")
                if (not isinstance(artifact, dict) or artifact.get("exists") is False
                        or not artifact.get("sha256")):
                    ev["valid"] = False
                    ev["metric"] = None
                    ev["error"] = sanitize_inline(ev.get("error") or "artifact missing", 500)
        if ev.get("error") is not None:
            ev["error"] = sanitize_inline(ev["error"], 500)
        return ev

    def _make_best_locked(self, ev: dict[str, Any], attempt: str, round_no: int, work: Path,
                          now: float, git_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        artifact_rel = self.cfg.artifact
        artifact_meta: dict[str, Any] | None = None
        if artifact_rel:
            ev_art = ev.get("artifact") if isinstance(ev.get("artifact"), dict) else {}
            src = Path(work) / artifact_rel
            snap: Path | None = None
            if src.is_file():
                try:
                    snap = snapshot_best(work, artifact_rel, self.cfg.best_dir)
                except OSError:
                    snap = None
            sha = ev_art.get("sha256")
            size = ev_art.get("size")
            if src.is_file():
                try:
                    if sha is None:
                        sha = sha256_file(src)
                    if size is None:
                        size = src.stat().st_size
                except OSError:
                    pass
            copy_rel = self._rel_to_project(snap) if snap is not None else None
            artifact_meta = {"path": artifact_rel, "sha256": sha, "size": size, "copy": copy_rel}
        best = {
            "metric": float(ev["metric"]),
            "round": int(round_no),
            "attempt": attempt,
            "fingerprint": ev.get("fingerprint"),
            "artifact": artifact_meta,
            "validated": True,
            "at": now,
        }
        if git_meta is not None:
            best["git"] = git_meta
        return best

    def _run_baseline(self) -> None:
        cfg = self.cfg
        ctx = self.ctx
        attempt = "000"
        attempt_dir = cfg.attempts_dir / attempt
        attempt_dir.mkdir(parents=True, exist_ok=True)
        with self.cond:
            ctx.active_evals += 1
            self._recompute_phase_locked()
            self._touch_locked()
            self._write_status_locked()
        res = self._run_capture(self._score_argv(cfg.project, attempt_dir), cwd=cfg.project,
                                timeout=cfg.attempt_timeout + 60, proc_key="baseline")
        with self.cond:
            ctx.active_evals = max(0, ctx.active_evals - 1)
            self._recompute_phase_locked()
        if res.get("aborted") or ctx.signal_received or ctx.stop_event.is_set():
            return
        ev = self._normalize_eval(res)
        try:
            atomic_write_json(attempt_dir / "eval.json", ev)
        except OSError:
            pass
        now = time.time()
        valid = bool(ev.get("valid")) and _is_number(ev.get("metric"))
        metric = float(ev["metric"]) if valid else None
        decision = "baseline" if valid else "invalid"
        with self.cond:
            fingerprint = ev.get("fingerprint") if isinstance(ev.get("fingerprint"), str) else None
            best = None
            git_meta: dict[str, Any] | None = None
            best_git: dict[str, Any] | None = None
            if cfg.versioning_git:
                baseline_sha = ctx.git_baseline_commit or self._git_ref_commit(self._baseline_branch())
                git_meta = {
                    "repo": self._git_repo_rel(),
                    "branch": self._baseline_branch(),
                    "commit": baseline_sha,
                    "parent": None,
                    "diffstat": "",
                }
                if baseline_sha:
                    best_git = self._best_git_meta(self._baseline_branch(), baseline_sha)
            if valid:
                best = self._make_best_locked(ev, attempt, 0, cfg.project, now, best_git)
                ctx.status["best"] = best
                self._sync_status_git_locked()
            artifact_meta = ev.get("artifact") if isinstance(ev.get("artifact"), dict) else {}
            entry = {
                "attempt": attempt,
                "round": 0,
                "worker": None,
                "parent": None,
                "direction": None,
                "decision": decision,
                "valid": valid,
                "metric": metric,
                "error": ev.get("error"),
                "delta": None,
                "fingerprint": fingerprint,
                "duplicate_of": None,
                "best_improved": bool(valid),
                "artifact_path": artifact_meta.get("path") or cfg.artifact,
                "artifact_sha256": artifact_meta.get("sha256"),
                "delegate": {"session": None, "status": None, "cost_usd": None, "summary": ""},
                "elapsed_s": round(float(res.get("elapsed_s") or 0.0), 3),
                "at": now,
                "git": git_meta,
            }
            entry = sanitize_entry(entry)
            ctx.ledger_entries.append(entry)
            try:
                self._append_ledger_locked(entry)
            except OSError as exc:
                ctx.status["last_error"] = f"ledger write failed: {exc}"
            self._write_record_locked(attempt_dir, entry, ev, "eval.json")
            ctx.status["last_eval"] = {"valid": valid, "metric": metric, "decision": decision,
                                       "error": sanitize_inline(ev.get("error"), 500) if ev.get("error") else None,
                                       "round": 0}
            ctx.status["no_progress_rounds"] = 0
            self._recompute_phase_locked()
            self._touch_locked()
            self._write_status_locked()
        if valid:
            self._print(f"baseline 000: keep metric={metric} best={metric} (round 0)")
        else:
            self._print(f"baseline 000: invalid error={sanitize_inline(ev.get('error'), 160)}")

    # ---- attempt allocation and preparation --------------------------------------------------------------

    def _allocate_locked(self, worker: int) -> dict[str, Any] | None:
        cfg = self.cfg
        ctx = self.ctx
        if ctx.stop_event.is_set() or ctx.admission_closed or ctx.achieved:
            return None
        if ctx.signal_received:
            return None
        if cfg.max_attempts and ctx.status["rounds"]["attempts_started"] >= cfg.max_attempts:
            self._close_admission_locked("max_attempts")
            return None
        reason = self._budget_close_reason_locked()
        if reason:
            self._close_admission_locked(reason)
            return None
        seq = ctx.next_seq
        ctx.next_seq += 1
        attempt = f"{seq:03d}"
        best = ctx.status.get("best")
        parent = {"attempt": best["attempt"], "round": best["round"]} if best else None
        best_metric = best.get("metric") if best else None
        best_round = best.get("round") if best else None
        best_attempt = best.get("attempt") if best else None
        directions = cfg.directions
        direction = directions[(worker + cfg.direction_offset + seq - 1) % len(directions)]
        now = time.time()
        ctx.status["rounds"]["attempts_started"] += 1
        ctx.reservations[attempt] = cfg.attempt_cost_usd
        self._refresh_spend_locked()
        ctx.status["active_children"].append({"attempt": attempt, "worker": worker, "pid": None,
                                              "started_at": now})
        ctx.active_delegates += 1
        self._recompute_phase_locked()
        self._touch_locked()
        self._write_status_locked()
        return {
            "attempt": attempt,
            "round": seq,
            "worker": worker,
            "parent": parent,
            "direction": direction,
            "started_at": now,
            "best_metric": best_metric,
            "best_round": best_round,
            "best_attempt": best_attempt,
            "attempt_dir": cfg.attempts_dir / attempt,
            "work": cfg.attempts_dir / attempt / "work",
            "brief": cfg.attempts_dir / attempt / "brief.md",
        }

    def _time_deadline(self) -> tuple[float | None, str | None]:
        cfg = self.cfg
        ctx = self.ctx
        candidates: list[tuple[float, str]] = []
        if cfg.hours is not None:
            candidates.append((ctx.start_time + cfg.hours * 3600.0, "time_budget"))
        if cfg.max_wall_clock_s is not None:
            candidates.append((ctx.start_time + cfg.max_wall_clock_s, "time_budget"))
        if cfg.deadline is not None:
            candidates.append((cfg.deadline, "deadline"))
        if not candidates:
            return None, None
        deadline, reason = min(candidates, key=lambda item: item[0])
        return deadline, reason

    def _deadline_reached(self) -> bool:
        deadline, _ = self._time_deadline()
        return deadline is not None and time.time() >= deadline

    def _cost_budget_exhausted_locked(self) -> bool:
        max_cost = self.cfg.max_cost_usd
        if max_cost is None:
            return False
        spend = self.ctx.status.get("spend") or {}
        committed = 0.0
        for key in ("delegates_usd", "orchestrator_usd", "reserved_usd"):
            value = spend.get(key)
            if _is_number(value):
                committed += float(value)
        committed = round(committed, 6)
        if committed >= max_cost:
            return True
        return round(committed + self.cfg.attempt_cost_usd, 6) > max_cost

    def _budget_close_reason_locked(self) -> str | None:
        cfg = self.cfg
        ctx = self.ctx
        cost_hit = self._cost_budget_exhausted_locked()
        deadline, time_reason = self._time_deadline()
        time_hit = deadline is not None and time.time() >= deadline
        if not cost_hit and not time_hit:
            return None
        if cfg.max_attempts and ctx.status["rounds"]["attempts_started"] >= cfg.max_attempts:
            return "max_attempts"
        if cost_hit:
            return "max_cost_usd"
        return time_reason

    def _enforce_budget_locked(self) -> None:
        ctx = self.ctx
        if ctx.stop_event.is_set() or ctx.admission_closed or ctx.achieved:
            return
        reason = self._budget_close_reason_locked()
        if reason:
            self._close_admission_locked(reason)

    def _brief_text(self, info: dict[str, Any]) -> str:
        cfg = self.cfg
        with self.cond:
            entries = list(self.ctx.ledger_entries[-4:])
            control = self._read_control_file()
            advice_raw = control.get("advice")
            research_raw = control.get("research")
            seen_generation = int(self.ctx.status.get("research_generation_seen") or 0)
        advice = [sanitize_inline(item, 300) for item in advice_raw if isinstance(item, str) and item.strip()] \
            if isinstance(advice_raw, list) else []
        research_lines = ""
        research_generation = 0
        if isinstance(research_raw, dict) and int(research_raw.get("generation") or 0) > seen_generation:
            raw_lines = research_raw.get("lines") or []
            cleaned = [sanitize_inline(str(line), 400) for line in raw_lines
                       if isinstance(line, str) and line.strip()]
            if cleaned:
                research_lines = "\n".join("- " + line for line in cleaned[:8])
                research_generation = int(research_raw.get("generation") or 0)
        info["research_generation"] = research_generation
        direction_word = "maximize" if cfg.direction == "max" else "minimize"
        target_line = ""
        if cfg.target is not None:
            comparator = ">=" if cfg.direction == "max" else "<="
            target_line = f"Target: {cfg.target:g} ({comparator})"
        if info["best_metric"] is not None:
            best_line = (f"Current best: metric={info['best_metric']} at round {info['best_round']} "
                         f"(attempt {info['best_attempt']})")
        else:
            best_line = "Current best: none yet"
        parent = info.get("parent")
        parent_line = ("Parent attempt: "
                       + (f"{parent['attempt']} (round {parent['round']})" if parent else "none"))
        brief_block = ""
        if cfg.brief_text.strip():
            brief_block = ("## Project brief\n\n"
                           + sanitize_block(cfg.brief_text.strip(), BRIEF_TEXT_LIMIT) + "\n")
        if entries:
            ledger_lines = "\n".join(
                "- " + json.dumps(sanitize_entry(entry), ensure_ascii=False, separators=(",", ":"))[:400]
                for entry in entries)
        else:
            ledger_lines = "- none"
        advice_lines = "\n".join("- " + item for item in advice) if advice else "- none"
        rules = cfg.rules or [DEFAULT_RULE]
        rule_lines = "\n".join("- " + sanitize_inline(rule, 500) for rule in rules)
        rendered = render_prompt(
            "worker_brief",
            objective=sanitize_inline(cfg.objective, 2000),
            attempt=info["attempt"], worker=info["worker"], round=info["round"],
            work=info["work"], artifact=cfg.artifact or "(no single artifact)",
            metric_key=cfg.metric_key, direction_word=direction_word,
            min_delta=f"{cfg.min_delta:g}", target_line=target_line, best_line=best_line,
            parent_line=parent_line, direction=sanitize_inline(info["direction"], 1000),
            brief_block=brief_block, ledger_lines=ledger_lines, advice_lines=advice_lines,
            research_lines=research_lines, rule_lines=rule_lines,
            artifact_or_workspace=cfg.artifact or "the workspace",
        )
        return rendered + "\n"


    def _copy_attempt_work(self, info: dict[str, Any]) -> None:
        cfg = self.cfg
        work: Path = info["work"]
        ignore_paths = [
            cfg.status_file, cfg.control_file, cfg.pid_file, cfg.log_file, cfg.ledger_file,
            cfg.attempts_dir, cfg.best_dir, cfg.git_dir,
        ]
        copy_project(cfg.project, work, ignore_paths)
        with self.cond:
            best = self.ctx.status.get("best")
            best_artifact = best.get("artifact") if isinstance(best, dict) else None
        if cfg.artifact and isinstance(best_artifact, dict):
            copy_rel = best_artifact.get("copy")
            if isinstance(copy_rel, str) and copy_rel:
                snapshot = cfg.project / copy_rel
                if snapshot.is_file():
                    dest = work / cfg.artifact
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                    shutil.copyfile(snapshot, tmp)
                    os.replace(tmp, dest)

    def _prepare_git_attempt(self, info: dict[str, Any]) -> None:
        cfg = self.cfg
        work: Path = info["work"]
        branch = cfg.versioning_branch_prefix + "attempt-" + info["attempt"]
        info["git"] = {
            "repo": self._git_repo_rel(),
            "branch": branch,
            "commit": None,
            "parent": None,
            "diffstat": "",
        }
        with self.git_lock:
            parent_commit = self._git_ref_commit(self._best_branch()) or self._git_ref_commit(
                self._baseline_branch())
            if not parent_commit:
                raise RunnerError("git repository has no baseline commit for attempt worktree.")
            if work.exists():
                shutil.rmtree(work)
            proc = self._run_git(["worktree", "add", "-q", "-b", branch, str(work), parent_commit],
                                 check=False)
            if proc.returncode != 0:
                detail = sanitize_inline(proc.stderr or proc.stdout or "", 300)
                error = f"git worktree add failed: {detail}"
                info["git"].update({"parent": parent_commit, "error": error})
                print(f"goal_runner: warning: attempt {info['attempt']} {error}", file=sys.stderr,
                      flush=True)
                self._copy_attempt_work(info)
                return
        info["git"]["parent"] = parent_commit

    def _prepare_attempt(self, info: dict[str, Any]) -> None:
        cfg = self.cfg
        attempt_dir: Path = info["attempt_dir"]
        attempt_dir.mkdir(parents=True, exist_ok=True)
        if cfg.versioning_git:
            self._prepare_git_attempt(info)
        else:
            self._copy_attempt_work(info)
        text = self._brief_text(info)
        info["brief"].write_text(text, encoding="utf-8")
        if info.get("research_generation"):
            with self.cond:
                self.ctx.status["research_generation_seen"] = int(info["research_generation"])
                self._write_status_locked()

    # ---- delegate and score ------------------------------------------------------------------------------

    def _delegate_attempt(self, info: dict[str, Any]) -> dict[str, Any]:
        cfg = self.cfg
        ctx = self.ctx
        argv = self._delegate_argv(info["work"], info["brief"])
        res = self._run_capture(argv, cwd=cfg.project, timeout=cfg.attempt_timeout + 60,
                                proc_key=info["attempt"], active_attempt=info["attempt"])
        elapsed = float(res.get("elapsed_s") or 0.0)
        with self.cond:
            ctx.active_delegates = max(0, ctx.active_delegates - 1)
            self._recompute_phase_locked()
            self._touch_locked()
            self._write_status_locked()
        if res.get("aborted") or ctx.signal_received or ctx.stop_event.is_set():
            parsed = parse_last_json_object(res.get("stdout") or "", type_filter="subagent_result")
            session = parsed.get("session") if isinstance(parsed, dict) else None
            usage = parsed.get("usage") if isinstance(parsed, dict) and isinstance(parsed.get("usage"), dict) else {}
            cost_raw = usage.get("cost_usd")
            cost_known = _is_number(cost_raw) and float(cost_raw) >= 0
            return {"ok": False, "aborted": True, "status": "aborted", "session": session,
                    "summary": "", "usage": usage, "cost_usd": float(cost_raw) if cost_known else 0.0,
                    "cost_unknown": not cost_known,
                    "error": ctx.stop_reason or "aborted", "elapsed_s": elapsed}
        if res.get("spawn_error"):
            return {"ok": False, "aborted": False, "status": "error", "session": None, "summary": "",
                    "usage": {}, "cost_usd": 0.0, "cost_unknown": True,
                    "error": f"cannot run freehand: {res['spawn_error']}", "elapsed_s": elapsed}
        if res.get("timed_out"):
            return {"ok": False, "aborted": False, "status": "timeout", "session": None, "summary": "",
                    "usage": {}, "cost_usd": 0.0, "cost_unknown": True,
                    "error": f"delegate timed out after {_fmt_num(cfg.attempt_timeout + 60)}s",
                    "elapsed_s": elapsed}
        parsed = parse_last_json_object(res.get("stdout") or "", type_filter="subagent_result")
        returncode = res.get("returncode")
        if not isinstance(parsed, dict):
            detail = sanitize_inline(res.get("stderr") or res.get("stdout") or "", 400)
            error = f"delegate produced no subagent_result (exit {returncode})"
            if detail:
                error += f": {detail}"
            return {"ok": False, "aborted": False, "status": "error", "session": None, "summary": "",
                    "usage": {}, "cost_usd": 0.0, "cost_unknown": True, "error": error,
                    "elapsed_s": elapsed}
        usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
        cost_raw = usage.get("cost_usd")
        cost_known = _is_number(cost_raw) and float(cost_raw) >= 0
        cost = float(cost_raw) if cost_known else 0.0
        ok = parsed.get("ok") is True and returncode == 0
        status = sanitize_inline(parsed.get("status") or ("done" if ok else "error"), 60)
        summary = sanitize_inline(parsed.get("summary") or "", 500)
        session = parsed.get("session")
        session_text = sanitize_inline(session, 200) if session is not None else None
        error = None
        if not ok:
            error = summary or f"delegate failed (status={status}, exit={returncode})"
        return {"ok": ok, "aborted": False, "status": status, "session": session_text,
                "summary": summary, "usage": usage, "cost_usd": cost, "cost_unknown": bool(not ok and not cost_known),
                "error": error, "elapsed_s": elapsed}

    def _score_attempt(self, info: dict[str, Any]) -> dict[str, Any]:
        cfg = self.cfg
        ctx = self.ctx
        attempt_dir: Path = info["attempt_dir"]
        with self.cond:
            ctx.active_evals += 1
            self._recompute_phase_locked()
            self._touch_locked()
            self._write_status_locked()
        res = self._run_capture(self._score_argv(info["work"], attempt_dir), cwd=cfg.project,
                                timeout=cfg.attempt_timeout + 60, proc_key=info["attempt"])
        with self.cond:
            ctx.active_evals = max(0, ctx.active_evals - 1)
            self._recompute_phase_locked()
        if res.get("aborted") or ctx.signal_received or ctx.stop_event.is_set():
            return {"aborted": True, "reason": ctx.stop_reason or "interrupted"}
        ev = self._normalize_eval(res)
        try:
            atomic_write_json(attempt_dir / "eval.json", ev)
        except OSError:
            pass
        return {"aborted": False, "eval": ev, "elapsed_s": float(res.get("elapsed_s") or 0.0)}

    # ---- finalize attempt paths --------------------------------------------------------------------------

    def _finalize_attempt_locked(self, attempt: str, outcome: dict[str, Any] | None,
                                 mark_unknown: bool = False) -> None:
        ctx = self.ctx
        ctx.reservations.pop(attempt, None)
        self._refresh_spend_locked()
        spend = ctx.status["spend"]
        if outcome is not None:
            try:
                spend["delegates_usd"] = round(spend["delegates_usd"] + float(outcome.get("cost_usd") or 0.0), 6)
            except (TypeError, ValueError):
                pass
        if mark_unknown or (outcome is not None and outcome.get("cost_unknown")):
            spend["unknown_cost"] = True
        ctx.status["active_children"] = [c for c in ctx.status["active_children"]
                                         if c.get("attempt") != attempt]

    def _delegate_info(self, outcome: dict[str, Any] | None) -> dict[str, Any]:
        if outcome is None:
            return {"session": None, "status": None, "cost_usd": None, "summary": ""}
        return {
            "session": outcome.get("session"),
            "status": outcome.get("status"),
            "cost_usd": outcome.get("cost_usd"),
            "summary": sanitize_inline(outcome.get("summary") or "", 300),
        }

    def _record_delegate_failure(self, info: dict[str, Any], outcome: dict[str, Any]) -> None:
        ctx = self.ctx
        now = time.time()
        error = sanitize_inline(outcome.get("error") or "delegate failed", 500)
        git_meta = self._finalize_git_attempt(info, "failed")
        with self.cond:
            ctx.status["rounds"]["attempts_failed"] += 1
            ctx.status["no_progress_rounds"] = int(ctx.status.get("no_progress_rounds") or 0) + 1
            ctx.status["last_error"] = error
            ctx.status["last_eval"] = {"valid": False, "metric": None, "decision": "invalid",
                                       "error": error, "round": info["round"]}
            entry = {
                "attempt": info["attempt"],
                "round": info["round"],
                "worker": info["worker"],
                "parent": info["parent"],
                "direction": info["direction"],
                "decision": "invalid",
                "valid": False,
                "metric": None,
                "error": error,
                "delta": None,
                "fingerprint": None,
                "duplicate_of": None,
                "best_improved": False,
                "artifact_path": None,
                "artifact_sha256": None,
                "delegate": self._delegate_info(outcome),
                "elapsed_s": round(now - info["started_at"], 3),
                "at": now,
                "git": git_meta,
            }
            entry = sanitize_entry(entry)
            ctx.ledger_entries.append(entry)
            try:
                self._append_ledger_locked(entry)
            except OSError as exc:
                ctx.status["last_error"] = f"ledger write failed: {exc}"
            self._write_record_locked(info["attempt_dir"], entry, None, None)
            self._finalize_attempt_locked(info["attempt"], outcome)
            self._recompute_phase_locked()
            self._touch_locked()
            self._write_status_locked()
            self.cond.notify_all()
        self._print(f"attempt {info['attempt']} worker {info['worker']} failed: {sanitize_inline(error, 160)}")

    def _abort_attempt(self, info: dict[str, Any], outcome: dict[str, Any] | None, *,
                       phase: str, reason: str) -> None:
        ctx = self.ctx
        now = time.time()
        error = sanitize_inline(f"aborted: {reason}", 300)
        git_meta = self._finalize_git_attempt(info, "aborted")
        with self.cond:
            ctx.status["rounds"]["attempts_failed"] += 1
            entry = {
                "attempt": info["attempt"],
                "round": info["round"],
                "worker": info["worker"],
                "parent": info["parent"],
                "direction": info["direction"],
                "decision": "invalid",
                "valid": False,
                "metric": None,
                "error": error,
                "delta": None,
                "fingerprint": None,
                "duplicate_of": None,
                "best_improved": False,
                "artifact_path": None,
                "artifact_sha256": None,
                "delegate": self._delegate_info(outcome),
                "elapsed_s": round(now - info["started_at"], 3),
                "at": now,
                "git": git_meta,
            }
            entry = sanitize_entry(entry)
            ctx.ledger_entries.append(entry)
            try:
                self._append_ledger_locked(entry)
            except OSError as exc:
                ctx.status["last_error"] = f"ledger write failed: {exc}"
            self._write_record_locked(info["attempt_dir"], entry, None, None)
            self._finalize_attempt_locked(info["attempt"], outcome,
                                          mark_unknown=(phase == "delegate" and outcome is None))
            self._recompute_phase_locked()
            self._touch_locked()
            self._write_status_locked()
            self.cond.notify_all()
        self._print(f"attempt {info['attempt']} worker {info['worker']} aborted: {sanitize_inline(reason, 120)}")

    def _commit_attempt(self, info: dict[str, Any], outcome: dict[str, Any], score: dict[str, Any]) -> str:
        cfg = self.cfg
        ctx = self.ctx
        ev = score["eval"]
        now = time.time()
        with self.cond:
            best_before = ctx.status.get("best")
            valid = bool(ev.get("valid")) and _is_number(ev.get("metric"))
            metric = float(ev["metric"]) if valid else None
            fingerprint = ev.get("fingerprint") if isinstance(ev.get("fingerprint"), str) else None
            duplicate_of = self._first_fingerprint_locked(fingerprint) if fingerprint else None
            direction = cfg.direction
            min_delta = cfg.min_delta
            delta: float | None = None
            improved = False
            if valid:
                if best_before is None or best_before.get("metric") is None:
                    improved = True
                else:
                    best_metric = float(best_before["metric"])
                    delta = metric - best_metric
                    # Same threshold as goal recording/verify: a gain of exactly min_delta is a keep.
                    improved = _metric_improved(metric, best_metric, direction, min_delta)
                decision = "keep" if improved else "discard"
            else:
                decision = "invalid"
            git_meta = self._finalize_git_attempt(info, decision) if cfg.versioning_git else None
            if decision == "keep":
                best_git: dict[str, Any] | None = None
                if cfg.versioning_git:
                    attempt_branch = ""
                    if isinstance(git_meta, dict):
                        attempt_branch = str(git_meta.get("branch") or "")
                    attempt_commit = (git_meta.get("commit")
                                      if isinstance(git_meta, dict) else None)
                    error_text = git_meta.get("error") if isinstance(git_meta, dict) else None
                    if error_text is None and isinstance(attempt_commit, str) and attempt_commit:
                        move_error = self._move_best_branch(attempt_commit)
                        if move_error is None:
                            best_git = self._best_git_meta(attempt_branch, attempt_commit)
                            self._sync_status_git_locked()
                        else:
                            best_git = self._best_git_meta(attempt_branch, attempt_commit)
                            best_git["error"] = move_error
                            if isinstance(git_meta, dict):
                                git_meta["error"] = move_error
                    else:
                        reason_text = str(error_text or "attempt commit missing")
                        best_git = self._best_git_meta(attempt_branch, None)
                        best_git["error"] = reason_text
                best_entry = self._make_best_locked(ev, info["attempt"], info["round"], info["work"], now,
                                                    best_git)
                ctx.status["best"] = best_entry
                ctx.status["no_progress_rounds"] = 0
            else:
                ctx.status["no_progress_rounds"] = int(ctx.status.get("no_progress_rounds") or 0) + 1
            ctx.status["rounds"]["attempts_completed"] += 1
            error = ev.get("error")
            ctx.status["last_eval"] = {"valid": valid, "metric": metric, "decision": decision,
                                       "error": sanitize_inline(error, 500) if error else None,
                                       "round": info["round"]}
            if valid:
                ctx.status["last_error"] = None
            artifact_meta = ev.get("artifact") if isinstance(ev.get("artifact"), dict) else {}
            entry = {
                "attempt": info["attempt"],
                "round": info["round"],
                "worker": info["worker"],
                "parent": info["parent"],
                "direction": info["direction"],
                "decision": decision,
                "valid": valid,
                "metric": metric,
                "error": sanitize_inline(error, 500) if error else None,
                "delta": delta,
                "fingerprint": fingerprint,
                "duplicate_of": duplicate_of,
                "best_improved": bool(improved and valid),
                "artifact_path": artifact_meta.get("path") or cfg.artifact,
                "artifact_sha256": artifact_meta.get("sha256"),
                "delegate": self._delegate_info(outcome),
                "elapsed_s": round(now - info["started_at"], 3),
                "at": now,
                "git": git_meta,
            }
            entry = sanitize_entry(entry)
            ctx.ledger_entries.append(entry)
            try:
                self._append_ledger_locked(entry)
            except OSError as exc:
                ctx.status["last_error"] = f"ledger write failed: {exc}"
            self._write_record_locked(info["attempt_dir"], entry, ev, "eval.json")
            self._finalize_attempt_locked(info["attempt"], outcome)
            achieved = False
            if valid and cfg.target is not None:
                reached = (metric >= cfg.target) if direction == "max" else (metric <= cfg.target)
                if reached:
                    achieved = True
                    ctx.achieved = True
                    ctx.stop_reason = "achieved"
                    ctx.stop_event.set()
                    ctx.admission_closed = True
                    ctx.status["status"] = "achieved"
                    ctx.status["achieved_by"] = "check"
                    comparator = ">=" if direction == "max" else "<="
                    ctx.status["message"] = f"target reached: metric={metric} {comparator} target={cfg.target:g}"
            self._recompute_phase_locked()
            self._touch_locked()
            self._write_status_locked()
            self.cond.notify_all()
            best_metric = ctx.status["best"]["metric"] if ctx.status.get("best") else None
            delta_text = f" delta={delta:g}" if delta is not None else ""
        if valid:
            line = (f"attempt {info['attempt']} worker {info['worker']} {decision} metric={metric}"
                    f"{delta_text} best={best_metric} dup={duplicate_of or '-'}"
                    f" cost=${float(outcome.get('cost_usd') or 0.0):.4f}"
                    f" elapsed={now - info['started_at']:.2f}s")
        else:
            line = (f"attempt {info['attempt']} worker {info['worker']} invalid"
                    f" error={sanitize_inline(error, 140)} best={best_metric}"
                    f" elapsed={now - info['started_at']:.2f}s")
        if achieved:
            line += " TARGET achieved"
        return line

    # ---- worker loop -------------------------------------------------------------------------------------

    def _worker_wait_and_allocate(self, worker: int) -> dict[str, Any] | None:
        ctx = self.ctx
        with self.cond:
            while True:
                self._poll_control_locked()
                if ctx.signal_received and not ctx.stop_started and not ctx.achieved:
                    self._start_immediate_stop_locked("interrupted")
                self._enforce_budget_locked()
                if ctx.stop_event.is_set() or ctx.admission_closed or ctx.achieved:
                    return None
                if ctx.pause_event.is_set():
                    self.cond.wait(0.1)
                    continue
                info = self._allocate_locked(worker)
                if info is not None:
                    return info
                if ctx.admission_closed or ctx.stop_event.is_set():
                    return None
                self.cond.wait(0.05)

    def _sleep_retry(self) -> bool:
        ctx = self.ctx
        deadline = time.monotonic() + self.cfg.retry_delay_s
        with self.cond:
            while True:
                if ctx.stop_event.is_set() or ctx.admission_closed:
                    return True
                if ctx.pause_event.is_set():
                    self.cond.wait(0.1)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self.cond.wait(min(0.1, remaining))

    def _retire_worker(self, worker: int, consecutive: int) -> None:
        ctx = self.ctx
        retired_all = False
        with self.cond:
            ctx.retired_count += 1
            if ctx.retired_count >= self.cfg.workers:
                retired_all = True
                if not ctx.achieved:
                    ctx.stop_reason = "all_workers_failed"
                    ctx.admission_closed = True
                    ctx.stop_event.set()
                    ctx.status["status"] = "stopping"
                    ctx.status["message"] = "all_workers_failed"
                    self._recompute_phase_locked()
                    self._touch_locked()
                    self._write_status_locked()
            self.cond.notify_all()
        self._print(f"worker {worker} retired after {consecutive} consecutive delegate failures")
        if retired_all:
            self._print("all workers retired; stopping")

    def _worker_loop(self, worker: int) -> None:
        ctx = self.ctx
        consecutive = 0
        while True:
            info = self._worker_wait_and_allocate(worker)
            if info is None:
                return
            try:
                self._prepare_attempt(info)
                with self.cond:
                    abort_before = ctx.stop_event.is_set()
                if abort_before:
                    self._abort_attempt(info, None, phase="prepare", reason=ctx.stop_reason or "stopped")
                    return
                outcome = self._delegate_attempt(info)
                if outcome.get("aborted"):
                    self._abort_attempt(info, outcome, phase="delegate",
                                        reason=ctx.stop_reason or "interrupted")
                    if ctx.stop_event.is_set():
                        return
                    continue
                if not outcome.get("ok"):
                    self._record_delegate_failure(info, outcome)
                    consecutive += 1
                    if consecutive >= self.cfg.retire_after:
                        self._retire_worker(worker, consecutive)
                        return
                    if self._sleep_retry():
                        return
                    continue
                consecutive = 0
                score = self._score_attempt(info)
                if score.get("aborted"):
                    self._abort_attempt(info, outcome, phase="score",
                                        reason=score.get("reason") or ctx.stop_reason or "interrupted")
                    if ctx.stop_event.is_set():
                        return
                    continue
                line = self._commit_attempt(info, outcome, score)
                self._print(line)
                if ctx.stop_event.is_set() or ctx.admission_closed:
                    return
            except Exception as exc:  # noqa: BLE001 -- a worker fault must not wedge the coordinator
                error = sanitize_inline(f"worker {worker} error: {exc}", 400)
                self._handle_worker_exception(worker, info, error)
                consecutive += 1
                if consecutive >= self.cfg.retire_after:
                    self._retire_worker(worker, consecutive)
                    return
                if self._sleep_retry():
                    return

    def _handle_worker_exception(self, worker: int, info: dict[str, Any], error: str) -> None:
        ctx = self.ctx
        git_meta = self._finalize_git_attempt(info, "error") if self.cfg.versioning_git else None
        with self.cond:
            ctx.status["last_error"] = error
            try:
                atomic_write_json(info["attempt_dir"] / "record.json", {
                    "attempt": info["attempt"], "round": info["round"], "worker": worker,
                    "decision": "invalid", "valid": False, "metric": None, "error": error,
                    "at": time.time(), "git": git_meta,
                })
            except OSError:
                pass
            if info["attempt"] in ctx.reservations or any(
                    c.get("attempt") == info["attempt"] for c in ctx.status["active_children"]):
                ctx.status["rounds"]["attempts_failed"] += 1
                self._finalize_attempt_locked(info["attempt"], None, mark_unknown=False)
                self._recompute_phase_locked()
                self._touch_locked()
                self._write_status_locked()
            self.cond.notify_all()
        print(f"goal_runner: {error}", file=sys.stderr, flush=True)

    # ---- coordinator -------------------------------------------------------------------------------------

    def _run_workers(self) -> None:
        ctx = self.ctx
        workers = [threading.Thread(target=self._worker_loop, args=(index,), name=f"goal-worker-{index}",
                                    daemon=True) for index in range(self.cfg.workers)]
        self.worker_threads.extend(workers)
        for thread in workers:
            thread.start()
        while True:
            with self.cond:
                self._poll_control_locked()
                if ctx.signal_received and not ctx.stop_started and not ctx.achieved:
                    self._start_immediate_stop_locked("interrupted")
                self._enforce_budget_locked()
                if ctx.stop_event.is_set():
                    now_mono = time.monotonic()
                    if ctx.first_kill_mono is None:
                        ctx.first_kill_mono = now_mono
                        self._signal_procs_locked(signal.SIGTERM)
                    elif now_mono - ctx.first_kill_mono > 2.0:
                        self._signal_procs_locked(signal.SIGKILL)
                if not any(thread.is_alive() for thread in workers):
                    break
                self.cond.wait(0.05)
        for thread in workers:
            thread.join(timeout=5.0)

    def _final_reason_locked(self) -> tuple[str, str, str | None]:
        ctx = self.ctx
        cfg = self.cfg
        if ctx.coord_error:
            message = sanitize_inline(ctx.coord_error, 300)
            if not ctx.status.get("last_error"):
                ctx.status["last_error"] = message
            return "error", message, None
        if ctx.achieved:
            return "achieved", str(ctx.status.get("message") or "target reached"), "check"
        if ctx.stop_started and ctx.stop_reason:
            return "stopped", ctx.stop_reason, None
        if ctx.stop_reason == "all_workers_failed":
            return "stopped", "all_workers_failed", None
        if cfg.max_attempts and ctx.status["rounds"]["attempts_started"] >= cfg.max_attempts:
            return "stopped", "max_attempts", None
        if self._cost_budget_exhausted_locked():
            return "stopped", "max_cost_usd", None
        deadline, time_reason = self._time_deadline()
        if deadline is not None and time_reason and time.time() >= deadline:
            return "stopped", time_reason, None
        if ctx.stop_reason:
            return "stopped", ctx.stop_reason, None
        return "stopped", "stopped", None

    def _finalize(self) -> None:
        ctx = self.ctx
        cfg = self.cfg
        if self.hb_thread is not None:
            self.hb_stop.set()
            self.hb_thread.join(timeout=1.0)
            self.hb_thread = None
        with self.cond:
            # Drain any leftover bookkeeping (all workers are joined by now).
            ctx.reservations.clear()
            self._refresh_spend_locked()
            final_status, message, achieved_by = self._final_reason_locked()
            ctx.status["active_children"] = []
            ctx.active_delegates = 0
            ctx.active_evals = 0
            ctx.paused = False
            ctx.final = True
            now = time.time()
            ctx.status["status"] = final_status
            ctx.status["phase"] = "idle"
            ctx.status["message"] = message
            ctx.status["achieved_by"] = achieved_by
            ctx.status["updated_at"] = now
            ctx.status["heartbeat_at"] = now
            ctx.heartbeat_at = now
            try:
                atomic_write_json(cfg.status_file, ctx.status)
            except OSError as exc:
                print(f"goal_runner: cannot write final status: {exc}", file=sys.stderr, flush=True)
            ctx.final_written = True
        self._print(self._summary_line(final_status, message))

    def _summary_line(self, final_status: str, message: str) -> str:
        status = self.ctx.status
        rounds = status.get("rounds") or {}
        best = status.get("best") or {}
        spend = status.get("spend") or {}
        best_metric = best.get("metric") if isinstance(best, dict) else None
        return (f"final: status={final_status} message={sanitize_inline(message, 160)}"
                f" run_id={self.ctx.run_id}"
                f" attempts={rounds.get('attempts_started', 0)}/{rounds.get('attempts_completed', 0)}"
                f" failed={rounds.get('attempts_failed', 0)}"
                f" best={best_metric if best_metric is not None else 'none'}"
                f" spend=${float(spend.get('delegates_usd') or 0.0):.4f}"
                f" unknown_cost={'true' if spend.get('unknown_cost') else 'false'}")

    def _print(self, line: str) -> None:
        with self.print_lock:
            print(line, flush=True)

    def run(self) -> int:
        ctx = self.ctx
        try:
            self._prepare()
        except RunnerError:
            raise
        except OSError as exc:
            print(f"goal_runner: cannot prepare run directory: {exc}", file=sys.stderr, flush=True)
            return 2
        try:
            with self.cond:
                self._poll_control_locked()
                if ctx.signal_received and not ctx.stop_started:
                    self._start_immediate_stop_locked("interrupted")
            if not ctx.stop_event.is_set() and not ctx.achieved and not ctx.baseline_done:
                self._run_baseline()
            with self.cond:
                if ctx.signal_received and not ctx.stop_started and not ctx.achieved:
                    self._start_immediate_stop_locked("interrupted")
                self._poll_control_locked()
            if not ctx.stop_event.is_set() and not ctx.achieved:
                self._run_workers()
        except Exception as exc:  # noqa: BLE001 -- report coordinator faults through status and stderr
            ctx.coord_error = str(exc)
            print(f"goal_runner: coordinator error: {exc}", file=sys.stderr, flush=True)
            with self.cond:
                ctx.admission_closed = True
                ctx.stop_event.set()
                ctx.stop_reason = ctx.stop_reason or "error"
                self._signal_procs_locked(signal.SIGKILL)
                self.cond.notify_all()
            for thread in list(self.worker_threads):
                thread.join(timeout=5.0)
        finally:
            try:
                self._finalize()
            finally:
                self._restore_signal_handlers()
        return 1 if ctx.coord_error else 0


# ---- CLI -----------------------------------------------------------------------------------------------------

def add_run_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the foreground `run` options, shared by `freehand goal runner` and `python -m freehand.goal_runner`."""
    parser.add_argument("--spec", required=True, metavar="PATH", help="goal spec JSON, relative to --project")
    parser.add_argument("--project", default=".", metavar="DIR", help="project directory (default: .)")
    parser.add_argument("--workers", type=int, default=2, metavar="N", help="parallel workers (default: 2)")
    parser.add_argument("--max-attempts", type=int, default=None, metavar="N",
                        help="attempt cap (default: spec budget.max_rounds or 0 for unlimited)")
    parser.add_argument("--hours", type=float, default=None, metavar="H",
                        help="wall-clock budget in hours (default: unlimited)")
    parser.add_argument("--resume", action="store_true",
                        help="resume an existing run instead of wiping attempts, best and ledger")
    parser.add_argument("--direction-offset", type=int, default=0, metavar="N",
                        help="direction rotation offset (default: 0)")
    parser.add_argument("--max-turns", type=int, default=40, metavar="N",
                        help="delegate turn limit (default: 40)")
    parser.add_argument("--attempt-cost-usd", type=float, default=0.5, metavar="X",
                        help="per-attempt cost cap and reservation in USD (default: 0.5)")
    parser.add_argument("--attempt-timeout", type=float, default=900.0, metavar="S",
                        help="per-attempt delegate timeout in seconds (default: 900)")
    parser.add_argument("--freehand", default=None, metavar="CMD",
                        help="freehand command (default: $FREEHAND_CMD or freehand)")
    parser.add_argument("--env-inherit", choices=sorted(ENV_INHERIT_CHOICES), default="core",
                        help="delegate --env-inherit policy (default: core)")
    parser.add_argument("--model", default=None, metavar="M", help="delegate model flag")
    parser.add_argument("--effort", default=None, metavar="E", help="delegate effort flag")
    parser.add_argument("--provider", default=None, metavar="P", help="delegate provider flag")
    parser.add_argument("--api-base", default=None, metavar="U", help="delegate api-base flag")
    parser.add_argument("--api-key-env", default=None, metavar="ENV", help="delegate api-key-env flag")
    parser.add_argument("--service", default=None, metavar="S", help="delegate service preset flag")
    parser.add_argument("--heartbeat-s", type=float, default=2.0, metavar="S",
                        help="status heartbeat interval in seconds (default: 2)")
    parser.add_argument("--retry-delay-s", type=float, default=2.0, metavar="S",
                        help="delay after a delegate failure in seconds (default: 2)")
    parser.add_argument("--retire-after", type=int, default=3, metavar="N",
                        help="consecutive delegate failures before a worker retires (default: 3)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="freehand goal runner",
                                     description="Parallel Freehand /goal worker orchestrator")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run the orchestrator in the foreground")
    add_run_arguments(run)
    return parser


def _positive_int(value: int, name: str, *, allow_zero: bool = False) -> int:
    low = 0 if allow_zero else 1
    if value < low:
        qualifier = ">= 0" if allow_zero else "> 0"
        raise RunnerError(f"{name} must be an integer {qualifier}.")
    return value


def _positive_float(value: float, name: str) -> float:
    if not _is_number(value) or float(value) <= 0:
        raise RunnerError(f"{name} must be a positive finite number.")
    return float(value)


def config_from_args(args: argparse.Namespace) -> RunnerConfig:
    project = Path(args.project).expanduser()
    try:
        project = project.resolve()
    except OSError as exc:
        raise RunnerError(f"Cannot resolve project directory: {exc}") from None
    if not project.is_dir():
        raise RunnerError(f"Project directory not found: {args.project}")
    workers = _positive_int(args.workers, "--workers")
    max_attempts_cli = args.max_attempts
    if max_attempts_cli is not None:
        _positive_int(max_attempts_cli, "--max-attempts", allow_zero=True)
    hours = None if args.hours is None else _positive_float(args.hours, "--hours")
    direction_offset = _positive_int(args.direction_offset, "--direction-offset", allow_zero=True)
    max_turns = _positive_int(args.max_turns, "--max-turns")
    attempt_cost = _positive_float(args.attempt_cost_usd, "--attempt-cost-usd")
    attempt_timeout = _positive_float(args.attempt_timeout, "--attempt-timeout")
    heartbeat_s = _positive_float(args.heartbeat_s, "--heartbeat-s")
    retry_delay_s = _positive_float(args.retry_delay_s, "--retry-delay-s")
    retire_after = _positive_int(args.retire_after, "--retire-after")
    if args.env_inherit not in ENV_INHERIT_CHOICES:
        raise RunnerError("--env-inherit must be all, core or none.")
    freehand_cmd = args.freehand or os.environ.get("FREEHAND_CMD") or "freehand"
    try:
        freehand_argv = shlex.split(freehand_cmd)
    except ValueError as exc:
        raise RunnerError(f"Invalid --freehand command: {exc}") from None
    if not freehand_argv:
        raise RunnerError("--freehand must be a non-empty command.")
    program = freehand_argv[0]
    if (os.sep in program or (os.altsep and os.altsep in program)
            or program.startswith("~")):
        expanded = Path(program).expanduser()
        if not expanded.is_absolute():
            expanded = Path.cwd() / expanded
        freehand_argv[0] = str(expanded.resolve())
    effort = args.effort
    if effort is not None:
        effort = effort.strip()
        if not effort:
            effort = None
        elif effort not in EFFORT_CHOICES:
            raise RunnerError("--effort must be one of none, low, medium, high, xhigh, max.")
    optional = {
        "model": args.model, "provider": args.provider, "api_base": args.api_base,
        "api_key_env": args.api_key_env, "service": args.service,
    }
    for key, value in list(optional.items()):
        if isinstance(value, str):
            optional[key] = value.strip() or None
    spec = load_spec_data(args.spec, project)
    ignore_budgets = spec["autonomy"]["ignore_budgets"]
    max_attempts = max_attempts_cli if max_attempts_cli is not None else (
        spec["max_rounds"] if spec["max_rounds"] is not None and not ignore_budgets else 0)
    paths = spec["paths"]
    return RunnerConfig(
        project=project,
        spec_path=spec["spec_path"],
        objective=spec["objective"],
        brief_text=spec["brief_text"],
        artifact=spec["artifact"],
        metric_key=spec["metric_key"],
        direction=spec["direction"],
        target=spec["target"],
        min_delta=spec["min_delta"],
        directions=spec["directions"],
        rules=spec["rules"],
        ignore_budgets=ignore_budgets,
        max_rounds_spec=spec["max_rounds"],
        max_cost_usd=None if ignore_budgets else spec["max_cost_usd"],
        deadline=None if ignore_budgets else spec["deadline"],
        max_wall_clock_s=None if ignore_budgets else spec["max_wall_clock_s"],
        resume=bool(args.resume),
        status_file=paths["status_file"][0],
        control_file=paths["control_file"][0],
        pid_file=paths["pid_file"][0],
        log_file=paths["log_file"][0],
        ledger_file=paths["ledger_file"][0],
        ledger_rel=paths["ledger_file"][1],
        workers=workers,
        max_attempts=max_attempts,
        hours=hours,
        direction_offset=direction_offset,
        max_turns=max_turns,
        attempt_cost_usd=attempt_cost,
        attempt_timeout=attempt_timeout,
        freehand_argv=freehand_argv,
        env_inherit=args.env_inherit,
        model=optional["model"],
        effort=effort,
        provider=optional["provider"],
        api_base=optional["api_base"],
        api_key_env=optional["api_key_env"],
        service=optional["service"],
        heartbeat_s=heartbeat_s,
        retry_delay_s=retry_delay_s,
        retire_after=retire_after,
        versioning_git=spec["versioning"]["git"],
        versioning_branch_prefix=spec["versioning"]["branch_prefix"],
    )


def run_from_args(args: argparse.Namespace) -> int:
    """Validate the run options and spec, then run the coordinator in the foreground."""
    try:
        cfg = config_from_args(args)
    except RunnerError as exc:
        print(f"goal_runner: error: {exc}", file=sys.stderr, flush=True)
        return 2
    runner = GoalRunner(cfg)
    try:
        return runner.run()
    except RunnerError as exc:
        print(f"goal_runner: error: {exc}", file=sys.stderr, flush=True)
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "command", "run") != "run":
        parser.error(f"unknown command: {args.command}")
    return run_from_args(args)


if __name__ == "__main__":
    sys.exit(main())
