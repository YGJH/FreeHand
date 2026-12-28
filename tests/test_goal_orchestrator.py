#!/usr/bin/env python3
"""Offline tests for the built-in `/goal` worker orchestrator (`freehand goal runner`).

Run from the repository root: `uv run pytest -q tests/test_goal_orchestrator.py`.
The runner subprocesses invoke `python -m freehand goal runner ...` from this repository's source tree. The fake
`freehand` shells out to the real `freehand goal score` when a freehand executable is available (`REAL_FREEHAND`,
the repo's `.venv/bin/freehand`, or `freehand` on PATH), and otherwise uses a minimal local scorer. Set
`FREEHAND_REPO` to point at another Freehand checkout if needed.
"""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"

FAKE_FREEHAND = r'''#!/usr/bin/env python3
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path


def parse_flag(args, name):
    if name in args:
        index = args.index(name)
        if index + 1 < len(args):
            return args[index + 1]
    return None


def load_config():
    path = os.environ.get("FAKE_FREEHAND_CONFIG")
    if path and Path(path).is_file():
        return json.loads(Path(path).read_text(encoding="utf-8"))
    return {}


def log_event(event):
    path = os.environ.get("FAKE_CALL_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")


def delegate(args):
    workdir = Path(parse_flag(args, "--workdir") or ".")
    brief = Path(parse_flag(args, "--brief") or "")
    text = brief.read_text(encoding="utf-8") if brief.is_file() else ""
    match = re.search(r"^Attempt:\s*(\d+)", text, re.M)
    attempt_id = match.group(1) if match else "0"
    attempt_no = int(attempt_id)
    wmatch = re.search(r"^Worker:\s*(\d+)", text, re.M)
    worker = int(wmatch.group(1)) if wmatch else 0
    cfg = load_config()
    artifact = workdir / "artifact.txt"
    prior = artifact.read_text(encoding="utf-8").strip() if artifact.is_file() else ""
    log_event({"cmd": "delegate", "attempt": attempt_id, "worker": worker, "prior": prior,
               "workdir": str(workdir)})
    sleep = float(cfg.get("sleep") or 0)
    if sleep > 0:
        time.sleep(sleep)
    fail_workers = [int(x) for x in cfg.get("fail_workers") or []]
    fail_attempts = [int(x) for x in cfg.get("fail_attempts") or []]
    fail = bool(cfg.get("fail")) or worker in fail_workers or attempt_no in fail_attempts
    if fail:
        result = {"type": "subagent_result", "ok": False, "status": "error",
                  "summary": cfg.get("fail_summary", "fake failure"), "session": "fake-fail-" + attempt_id,
                  "usage": {}, "exit_code": 1}
        print(json.dumps(result), flush=True)
        return 1
    values = cfg.get("values") or {}
    if attempt_id in values or str(attempt_no) in values:
        value = float(values[attempt_id] if attempt_id in values else values[str(attempt_no)])
    else:
        prior_value = float(prior) if prior else 0.0
        value = prior_value + float(cfg.get("step", 1.0))
    artifact.write_text(f"{value}\n", encoding="utf-8")
    usage = {"model_calls": 1}
    if not cfg.get("omit_cost"):
        usage["cost_usd"] = float(cfg.get("cost_usd", 0.1))
    result = {"type": "subagent_result", "ok": True, "status": "done",
              "summary": str(cfg.get("summary", "ok")), "session": "fake-" + attempt_id,
              "usage": usage, "exit_code": 0}
    print(json.dumps(result), flush=True)
    return 0


def goal_score(args):
    real = os.environ.get("REAL_FREEHAND")
    if real:
        cmd = shlex.split(real) + ["goal", "score"] + args
        os.execvp(cmd[0], cmd)
    spec_path = Path(parse_flag(args, "--spec") or "")
    cwd = Path(parse_flag(args, "--cwd") or ".")
    attempt_dir = Path(parse_flag(args, "--attempt-dir") or "attempt")
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    success = spec["success"]
    artifact_rel = success.get("artifact")
    result = {"valid": False, "metric": None, "error": None, "fingerprint": None,
              "artifact": None, "direction": success.get("direction")}
    abs_artifact = (cwd / artifact_rel).resolve() if artifact_rel else None
    if abs_artifact is not None and not abs_artifact.is_file():
        result["error"] = f"Artifact not found: {artifact_rel}"
    else:
        if abs_artifact is not None:
            data = abs_artifact.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            attempt_dir.mkdir(parents=True, exist_ok=True)
            dest = attempt_dir / ("artifact" + abs_artifact.suffix)
            dest.write_bytes(data)
            result["artifact"] = {"path": artifact_rel, "exists": True, "sha256": sha,
                                  "size": len(data),
                                  "copy": f"attempts/{attempt_dir.name}/{dest.name}"}
            result["fingerprint"] = sha
        env = dict(os.environ)
        env["GOAL_ARTIFACT"] = str(abs_artifact) if abs_artifact else ""
        proc = subprocess.run(success["evaluate"], shell=True, cwd=str(cwd), env=env,
                              capture_output=True, text=True,
                              timeout=float(success.get("timeout_s", 30)))
        try:
            parsed = json.loads(proc.stdout.strip().splitlines()[-1])
            result["metric"] = float(parsed[success["metric_key"]])
            result["valid"] = True
        except Exception as exc:
            result["error"] = f"bad evaluator output: {exc}"
    print(json.dumps(result), flush=True)
    return 0 if result["valid"] else 1


def main():
    argv = sys.argv[1:]
    if argv[:1] == ["delegate"]:
        return delegate(argv[1:])
    if argv[:2] == ["goal", "score"]:
        return goal_score(argv[2:])
    print("fake freehand: unsupported command " + " ".join(argv), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
'''


def freehand_bin() -> str | None:
    env = os.environ.get("REAL_FREEHAND")
    if env:
        return env
    repo = Path(os.environ.get("FREEHAND_REPO", str(REPO)))
    for candidate in (repo / ".venv" / "bin" / "freehand", Path("/home/charles/.local/bin/freehand")):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("freehand")


def wait_until(predicate, timeout: float = 15.0, interval: float = 0.05, what: str = "condition"):
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
        except Exception as exc:  # noqa: BLE001 -- polled file may be mid-replace
            last_error = exc
            value = False
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what}" + (f" ({last_error})" if last_error else ""))


class GoalRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="goal-orchestrator-test-")
        self.tmp = Path(self._tmp.name)
        self.fake = self.tmp / "fake_freehand.py"
        self.fake.write_text(FAKE_FREEHAND, encoding="utf-8")
        self.fake.chmod(0o755)
        self.calls = self.tmp / "fake_calls.jsonl"
        self.config_path = self.tmp / "fake_config.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- helpers ---------------------------------------------------------------------------------------

    def make_project(self, *, target=None, max_rounds=None, budget=None, directions=None,
                     brief_text=None, direction="max", min_delta=0.1, extra_runner=None,
                     initial_artifact="1.0", versioning=None, autonomy=None,
                     rules=None) -> tuple[Path, Path]:
        project = self.tmp / "project"
        project.mkdir(parents=True, exist_ok=True)
        (project / "artifact.txt").write_text(f"{initial_artifact}\n", encoding="utf-8")
        evaluator = project / "eval.py"
        evaluator.write_text(
            "import json, os\nfrom pathlib import Path\n"
            "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text().strip())}))\n",
            encoding="utf-8",
        )
        success = {
            "evaluate": f"{shlex.quote(sys.executable)} eval.py",
            "metric_key": "score",
            "direction": direction,
            "artifact": "artifact.txt",
            "min_delta": min_delta,
            "repeats": 1,
            "timeout_s": 10,
            "frozen_files": [],
        }
        if target is not None:
            success["target"] = target
        spec = {"version": 2, "objective": "maximize the artifact score with parallel workers",
                "success": success, "budget": {}}
        if budget:
            spec["budget"].update(budget)
        if max_rounds is not None:
            spec["budget"]["max_rounds"] = max_rounds
        if directions is not None:
            spec["directions"] = directions
        if brief_text is not None:
            (project / "BRIEF.md").write_text(brief_text, encoding="utf-8")
            spec["brief"] = "BRIEF.md"
        if versioning is not None:
            spec["versioning"] = versioning
        if autonomy is not None:
            spec["autonomy"] = autonomy
        if rules is not None:
            spec["rules"] = rules
        runner = {
            "command": "true",
            "status_file": "research/status.json",
            "control_file": "research/control.json",
            "pid_file": "research/runner.pid",
            "log_file": "research/runner.log",
            "poll_s": 0.05,
            "stale_s": 30,
        }
        if extra_runner:
            runner.update(extra_runner)
        spec["runner"] = runner
        spec_path = project / "goal-spec.json"
        spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
        return project, spec_path

    def write_config(self, config: dict) -> None:
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def make_env(self) -> dict[str, str]:
        env = os.environ.copy()
        real = freehand_bin()
        if real:
            env["REAL_FREEHAND"] = shlex.join([real])
        else:
            env.pop("REAL_FREEHAND", None)
        env["FAKE_FREEHAND_CONFIG"] = str(self.config_path)
        env["FAKE_CALL_LOG"] = str(self.calls)
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(SRC) + (os.pathsep + existing if existing else "")
        return env

    def runner_cmd(self, project: Path, extra: list[str] | None = None) -> list[str]:
        cmd = [sys.executable, "-m", "freehand", "goal", "runner", "--project", str(project),
               "--freehand", shlex.quote(str(self.fake))]
        if extra:
            cmd.extend(extra)
        return cmd

    def run_runner(self, project: Path, extra: list[str] | None = None, timeout: float = 60.0):
        return subprocess.run(self.runner_cmd(project, extra), env=self.make_env(),
                              capture_output=True, text=True, timeout=timeout)

    def start_runner(self, project: Path, extra: list[str] | None = None) -> subprocess.Popen[str]:
        return subprocess.Popen(self.runner_cmd(project, extra), env=self.make_env(),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    @staticmethod
    def read_json(path: Path):
        return json.loads(path.read_text(encoding="utf-8"))

    def git_bare(self, project: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        repo = project / "research" / "git" / "repo.git"
        return subprocess.run(["git", "--no-pager", f"--git-dir={repo}", *args],
                              capture_output=True, text=True, check=True)

    def git_work(self, work: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "--no-pager", "-C", str(work), *args],
                              capture_output=True, text=True, check=True)

    def git_branches(self, project: Path) -> set[str]:
        proc = self.git_bare(project, ["for-each-ref", "--format=%(refname:short)", "refs/heads"])
        return {line.strip() for line in proc.stdout.splitlines() if line.strip()}

    def snapshot_tree(self, root: Path) -> dict[str, bytes]:
        return {
            path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()
        }


    def read_status(self, project: Path) -> dict:
        return self.read_json(project / "research" / "status.json")

    def read_ledger(self, project: Path) -> list[dict]:
        path = project / "research" / "ledger.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    # ---- validation ------------------------------------------------------------------------------------

    def test_cli_and_spec_validation_exit_2(self):
        project, spec_path = self.make_project()
        self.write_config({})
        base = ["--spec", "goal-spec.json"]
        cases = [
            (["--workers", "0"], "--workers"),
            (["--workers", "-1"], "--workers"),
            (["--max-attempts", "-1"], "--max-attempts"),
            (["--hours", "0"], "--hours"),
            (["--direction-offset", "-2"], "--direction-offset"),
            (["--max-turns", "0"], "--max-turns"),
            (["--attempt-cost-usd", "0"], "--attempt-cost-usd"),
            (["--attempt-timeout", "-5"], "--attempt-timeout"),
            (["--heartbeat-s", "0"], "--heartbeat-s"),
            (["--retry-delay-s", "0"], "--retry-delay-s"),
            (["--retire-after", "0"], "--retire-after"),
            (["--env-inherit", "bogus"], "--env-inherit"),
            (["--effort", "bogus"], "--effort"),
        ]
        for extra, needle in cases:
            proc = self.run_runner(project, base + extra)
            self.assertEqual(proc.returncode, 2, f"{extra}: {proc.stderr}")
            self.assertIn(needle, proc.stderr.lower())
            self.assertFalse((project / "research" / "status.json").exists())
        proc = self.run_runner(project, ["--spec", "missing.json"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("goal spec", proc.stderr.lower())
        (project / "bad.json").write_text("{not json", encoding="utf-8")
        proc = self.run_runner(project, ["--spec", "bad.json"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("json", proc.stderr.lower())
        bad_spec = json.loads(spec_path.read_text(encoding="utf-8"))
        bad_spec["version"] = 1
        (project / "v1.json").write_text(json.dumps(bad_spec), encoding="utf-8")
        proc = self.run_runner(project, ["--spec", "v1.json"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("version", proc.stderr.lower())

    # ---- main run --------------------------------------------------------------------------------------

    def test_run_parallel_keep_discard_duplicate_best_snapshot(self):
        project, _ = self.make_project(max_rounds=4, brief_text="Follow the project brief.\nKeep it simple.")
        for junk in (".git/config", ".venv/bin/x", "venv/y", "node_modules/pkg/index.js",
                     "__pycache__/a.pyc", ".freehand/settings.json", ".state/db"):
            path = project / junk
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("junk", encoding="utf-8")
        (project / "notes").mkdir()
        (project / "notes" / "keep.txt").write_text("keep me", encoding="utf-8")
        research = project / "research"
        research.mkdir()
        (research / "notes.txt").write_text("project research note", encoding="utf-8")
        control = {"version": 1, "revision": 7, "pause": False, "stop": False, "reason": None,
                   "advice": ["focus on the bottleneck"], "extra": "keep-me"}
        (research / "control.json").write_text(json.dumps(control), encoding="utf-8")
        (research / "attempts" / "old").mkdir(parents=True)
        (research / "attempts" / "old" / "stale.txt").write_text("old", encoding="utf-8")
        (research / "best").mkdir()
        (research / "best" / "old.txt").write_text("old", encoding="utf-8")
        (research / "ledger.jsonl").write_text('{"attempt":"999"}\n', encoding="utf-8")
        # Values are chosen so selection is independent of worker completion order: only attempt 004 beats
        # the baseline; 003 duplicates the baseline artifact; 001/002 are below the baseline.
        self.write_config({"values": {"1": 0.5, "2": 0.4, "3": 1.0, "4": 3.0}, "cost_usd": 0.1,
                           "summary": "ok\n\x00good"})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "2", "--heartbeat-s", "0.2",
            "--max-turns", "5", "--attempt-cost-usd", "0.5", "--attempt-timeout", "30",
            "--env-inherit", "core", "--retry-delay-s", "0.05",
        ], timeout=90)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(proc.stderr.strip(), "")
        self.assertIn("final: status=stopped message=max_attempts", proc.stdout)
        self.assertIn("baseline 000", proc.stdout)
        self.assertGreaterEqual(proc.stdout.count("attempt 00"), 4)

        status = self.read_status(project)
        self.assertEqual(status["version"], 1)
        self.assertTrue(re.match(r"^\d{8}T\d{6}-[0-9a-f]{6}$", status["run_id"]), status["run_id"])
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["message"], "max_attempts")
        self.assertIsNone(status["achieved_by"])
        self.assertEqual(status["ledger_file"], "research/ledger.jsonl")
        self.assertEqual(status["rounds"], {"attempts_started": 4, "attempts_completed": 4,
                                            "attempts_failed": 0})
        self.assertEqual(status["active_children"], [])
        self.assertIsNone(status["last_error"])
        self.assertGreaterEqual(status["heartbeat_at"], status["updated_at"] - 0.001)
        best = status["best"]
        self.assertEqual(best["metric"], 3.0)
        self.assertEqual(best["round"], 4)
        self.assertEqual(best["attempt"], "004")
        self.assertEqual(best["artifact"]["path"], "artifact.txt")
        self.assertEqual(best["artifact"]["copy"], "research/best/artifact.txt")
        self.assertEqual(best["artifact"]["size"], len("3.0\n"))
        self.assertTrue(best["validated"])
        self.assertTrue(best["fingerprint"])
        snapshot = research / "best" / "artifact.txt"
        self.assertTrue(snapshot.is_file())
        self.assertEqual(snapshot.read_text(encoding="utf-8"), "3.0\n")
        self.assertAlmostEqual(status["spend"]["delegates_usd"], 0.4, places=6)
        self.assertEqual(status["spend"]["reserved_usd"], 0.0)
        self.assertEqual(status["spend"]["orchestrator_usd"], 0.0)
        self.assertFalse(status["spend"]["unknown_cost"])

        # Fresh run dir: stale attempts/best/ledger removed, control preserved untouched.
        self.assertFalse((research / "attempts" / "old").exists())
        self.assertFalse((research / "best" / "old.txt").exists())
        self.assertEqual((research / "control.json").read_text(encoding="utf-8"), json.dumps(control))
        pid_record = self.read_json(research / "runner.pid")
        self.assertIsInstance(pid_record["pid"], int)
        self.assertGreater(pid_record["pid"], 0)
        self.assertIsInstance(pid_record["started_at"], (int, float))
        if os.name != "nt":
            self.assertIsInstance(pid_record["pgid"], int)

        # Attempt layout, records, eval files, ledger.
        for number in ("000", "001", "002", "003", "004"):
            attempt_dir = research / "attempts" / number
            self.assertTrue((attempt_dir / "record.json").is_file(), number)
            self.assertTrue((attempt_dir / "eval.json").is_file(), number)
        for number in ("001", "002", "003", "004"):
            attempt_dir = research / "attempts" / number
            self.assertTrue((attempt_dir / "brief.md").is_file())
            self.assertTrue((attempt_dir / "work").is_dir())
        ledger = self.read_ledger(project)
        self.assertEqual(len(ledger), 5)
        by_attempt = {row["attempt"]: row for row in ledger}
        self.assertEqual(by_attempt["000"]["decision"], "baseline")
        self.assertEqual(by_attempt["000"]["metric"], 1.0)
        self.assertEqual(by_attempt["000"]["round"], 0)
        self.assertIsNone(by_attempt["000"]["parent"])
        self.assertTrue(by_attempt["000"]["best_improved"])
        self.assertEqual(by_attempt["001"]["decision"], "discard")
        self.assertEqual(by_attempt["001"]["metric"], 0.5)
        self.assertLess(by_attempt["001"]["delta"], 0)
        self.assertEqual(by_attempt["001"]["parent"], {"attempt": "000", "round": 0})
        self.assertFalse(by_attempt["001"]["best_improved"])
        self.assertEqual(by_attempt["001"]["delegate"]["session"], "fake-001")
        self.assertEqual(by_attempt["001"]["delegate"]["status"], "done")
        self.assertEqual(by_attempt["001"]["delegate"]["cost_usd"], 0.1)
        self.assertEqual(status["last_eval"]["decision"], ledger[-1]["decision"])
        self.assertEqual(status["last_eval"]["metric"], ledger[-1]["metric"])
        self.assertEqual(status["last_eval"]["round"], ledger[-1]["round"])
        self.assertEqual(by_attempt["002"]["decision"], "discard")
        self.assertEqual(by_attempt["002"]["metric"], 0.4)
        self.assertLess(by_attempt["002"]["delta"], 0)
        self.assertFalse(by_attempt["002"]["best_improved"])
        self.assertIsNone(by_attempt["002"]["duplicate_of"])
        self.assertEqual(by_attempt["003"]["decision"], "discard")
        self.assertEqual(by_attempt["003"]["metric"], 1.0)
        self.assertLessEqual(by_attempt["003"]["delta"], 0.0)
        self.assertEqual(by_attempt["003"]["duplicate_of"], "000")
        self.assertFalse(by_attempt["003"]["best_improved"])
        self.assertEqual(by_attempt["004"]["decision"], "keep")
        self.assertEqual(by_attempt["004"]["metric"], 3.0)
        self.assertEqual(by_attempt["004"]["delta"], 2.0)
        self.assertEqual(by_attempt["004"]["parent"], {"attempt": "000", "round": 0})
        self.assertTrue(by_attempt["004"]["best_improved"])
        required = {"attempt", "round", "worker", "parent", "direction", "decision", "valid", "metric",
                    "error", "delta", "fingerprint", "duplicate_of", "best_improved", "artifact_path",
                    "artifact_sha256", "delegate", "elapsed_s", "at"}
        for row in ledger:
            self.assertTrue(required.issubset(row.keys()), row)
            self.assertNotIn("\x00", json.dumps(row))
            self.assertNotIn("\n", row["delegate"]["summary"])
        self.assertEqual(by_attempt["001"]["delegate"]["summary"], "ok good")
        eval_one = self.read_json(research / "attempts" / "001" / "eval.json")
        self.assertTrue(eval_one["valid"])
        self.assertEqual(eval_one["metric"], 0.5)
        self.assertEqual(eval_one["artifact"]["path"], "artifact.txt")
        self.assertTrue(eval_one["fingerprint"])
        if freehand_bin():
            self.assertIn("evaluation", eval_one)
        record_one = self.read_json(research / "attempts" / "001" / "record.json")
        self.assertEqual(record_one["attempt"], "001")
        self.assertEqual(record_one["decision"], by_attempt["001"]["decision"])
        self.assertEqual(record_one["eval_file"], "eval.json")

        # Work copy ignores heavy and run-owned paths, copies other project files.
        work = research / "attempts" / "001" / "work"
        # The git worktree has a .git pointer file, not a copy of the project's .git directory.
        self.assertTrue((work / ".git").is_file())
        self.assertFalse((work / ".git" / "config").exists())
        for ignored in (".venv", "venv", "node_modules", "__pycache__", ".freehand", ".state"):
            self.assertFalse((work / ignored).exists(), ignored)
        for run_file in ("status.json", "control.json", "runner.pid", "runner.log", "ledger.jsonl",
                         "attempts", "best"):
            self.assertFalse((work / "research" / run_file).exists(), run_file)
        self.assertEqual((work / "notes" / "keep.txt").read_text(encoding="utf-8"), "keep me")
        self.assertEqual((work / "research" / "notes.txt").read_text(encoding="utf-8"),
                         "project research note")
        self.assertTrue((work / "eval.py").is_file())

        # Brief content.
        brief = (research / "attempts" / "001" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("maximize the artifact score with parallel workers", brief)
        self.assertIn("Attempt: 001", brief)
        self.assertIn("Artifact: artifact.txt", brief)
        self.assertIn("Direction: ", brief)
        self.assertIn("Follow the project brief.", brief)
        self.assertIn("focus on the bottleneck", brief)
        self.assertIn("baseline", brief)
        self.assertIn("Do not claim or report a score", brief)
        self.assertIn("Return a concise report", brief)
        calls = [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sorted(call["attempt"] for call in calls if call["cmd"] == "delegate"),
                         ["001", "002", "003", "004"])
        for call in calls:
            if call["cmd"] == "delegate":
                self.assertTrue(call["workdir"].endswith(f"attempts/{call['attempt']}/work"))

    def test_baseline_invalid_continues_and_first_valid_attempt_becomes_best(self):
        project, _ = self.make_project()
        (project / "artifact.txt").unlink()
        self.write_config({"values": {"1": 2.0}, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "max_attempts")
        self.assertEqual(status["rounds"], {"attempts_started": 1, "attempts_completed": 1,
                                            "attempts_failed": 0})
        self.assertEqual(status["best"]["metric"], 2.0)
        self.assertEqual(status["best"]["attempt"], "001")
        ledger = {row["attempt"]: row for row in self.read_ledger(project)}
        self.assertEqual(ledger["000"]["decision"], "invalid")
        self.assertFalse(ledger["000"]["valid"])
        self.assertIsNone(ledger["000"]["metric"])
        self.assertIn("Artifact not found", ledger["000"]["error"])
        self.assertEqual(ledger["001"]["decision"], "keep")
        self.assertIsNone(ledger["001"]["parent"])
        self.assertTrue(ledger["001"]["best_improved"])
        self.assertTrue((project / "research" / "best" / "artifact.txt").is_file())

    def test_best_snapshot_copied_direction_rotation_and_advice(self):
        project, _ = self.make_project(directions=["direction alpha", "direction beta"],
                                       brief_text="Brief body text.")
        research = project / "research"
        research.mkdir()
        control = {"version": 1, "revision": 2, "pause": False, "stop": False, "reason": None,
                   "advice": ["try smaller steps", "check edge cases"]}
        (research / "control.json").write_text(json.dumps(control), encoding="utf-8")
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "2",
            "--direction-offset", "1", "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "max_attempts")
        self.assertEqual(status["best"]["metric"], 3.0)
        self.assertEqual(status["best"]["attempt"], "002")
        self.assertEqual(status["rounds"], {"attempts_started": 2, "attempts_completed": 2,
                                            "attempts_failed": 0})
        calls = [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]
        by_attempt = {call["attempt"]: call for call in calls if call["cmd"] == "delegate"}
        self.assertEqual(by_attempt["001"]["prior"], "1.0")
        self.assertEqual(by_attempt["002"]["prior"], "2.0", "best snapshot must seed the next workdir")
        brief_one = (research / "attempts" / "001" / "brief.md").read_text(encoding="utf-8")
        brief_two = (research / "attempts" / "002" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Direction: direction beta", brief_one)
        self.assertIn("Direction: direction alpha", brief_two)
        self.assertIn("try smaller steps", brief_one)
        self.assertIn("check edge cases", brief_two)
        self.assertIn("Brief body text.", brief_two)
        self.assertIn("Current best: metric=2.0 at round 1 (attempt 001)", brief_two)
        self.assertIn('"attempt":"001"', brief_two)
        self.assertEqual((research / "attempts" / "002" / "work" / "artifact.txt").read_text(),
                         "3.0\n")
        ledger = self.read_ledger(project)
        self.assertEqual(len(ledger), 3)
        second = {row["attempt"]: row for row in ledger}["002"]
        self.assertEqual(second["parent"], {"attempt": "001", "round": 1})
        self.assertEqual(second["delta"], 1.0)
        self.assertEqual(second["decision"], "keep")
        self.assertIsNone(second["duplicate_of"])
        self.assertEqual((research / "control.json").read_text(encoding="utf-8"), json.dumps(control))

    def test_target_achieved_stops_and_reports_check(self):
        project, _ = self.make_project(target=2.5)
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "achieved")
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["achieved_by"], "check")
        self.assertIn("target reached", status["message"])
        self.assertIn("3.0", status["message"])
        self.assertEqual(status["best"]["metric"], 3.0)
        self.assertEqual(status["best"]["attempt"], "002")
        self.assertEqual(status["rounds"], {"attempts_started": 2, "attempts_completed": 2,
                                            "attempts_failed": 0})
        self.assertEqual(status["active_children"], [])
        self.assertFalse((project / "research" / "attempts" / "003").exists())
        self.assertIn("final: status=achieved", proc.stdout)

    def test_min_direction_target_and_selection(self):
        project, _ = self.make_project(target=5.0, direction="min", min_delta=0.1,
                                       initial_artifact="10.0")
        self.write_config({"values": {"1": 4.0}, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "5",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "achieved")
        self.assertEqual(status["best"]["metric"], 4.0)
        self.assertEqual(status["rounds"]["attempts_completed"], 1)
        ledger = self.read_ledger(project)
        self.assertEqual(ledger[-1]["decision"], "keep")
        self.assertEqual(ledger[-1]["delta"], -6.0)

    # ---- control, pause/resume/stop --------------------------------------------------------------------

    def test_control_pause_resume_stop(self):
        project, _ = self.make_project()
        self.write_config({"sleep": 5.0, "step": 1.0, "cost_usd": 0.1})
        proc = self.start_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--attempt-timeout", "15", "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ])
        try:
            status_path = project / "research" / "status.json"
            control_path = project / "research" / "control.json"
            active = wait_until(
                lambda: (lambda s: s["active_children"] and s["active_children"][0].get("pid")
                         and s["rounds"]["attempts_started"] >= 1 and s)(
                    self.read_json(status_path)),
                timeout=10, what="active child")
            child_pid = active["active_children"][0]["pid"]
            self.assertIsInstance(child_pid, int)
            control = self.read_json(control_path)
            self.assertEqual(control, {"version": 1, "revision": 0, "pause": False, "stop": False,
                                       "reason": None, "advice": []})
            control.update({"revision": 1, "pause": True})
            control_path.write_text(json.dumps(control), encoding="utf-8")
            wait_until(lambda: self.read_json(status_path)["status"] == "paused"
                       and self.read_json(status_path)["phase"] == "waiting",
                       timeout=5, what="paused status")
            control.update({"revision": 2, "pause": False})
            control_path.write_text(json.dumps(control), encoding="utf-8")
            wait_until(lambda: self.read_json(status_path)["status"] == "running"
                       and self.read_json(status_path)["phase"] != "waiting",
                       timeout=5, what="resumed status")
            control.update({"revision": 3, "stop": True, "reason": "off"})
            control_path.write_text(json.dumps(control), encoding="utf-8")
            out, err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, err + out)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "off")
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["active_children"], [])
        self.assertIn("final: status=stopped message=off", out)
        self.assertEqual(self.read_json(control_path), control)
        wait_until(lambda: not self._pid_alive(child_pid), timeout=5, what="child process gone")

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text()
            state = stat_text.rsplit(")", 1)[1].split()[0]
            return state != "Z"
        except OSError:
            return True

    def test_control_stop_without_reason(self):
        project, _ = self.make_project()
        self.write_config({"sleep": 5.0, "cost_usd": 0.1})
        proc = self.start_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--attempt-timeout", "15", "--heartbeat-s", "0.2",
        ])
        try:
            status_path = project / "research" / "status.json"
            control_path = project / "research" / "control.json"
            wait_until(lambda: self.read_json(status_path)["active_children"],
                       timeout=10, what="active child")
            control = self.read_json(control_path)
            control.update({"revision": 1, "stop": True})
            control_path.write_text(json.dumps(control), encoding="utf-8")
            out, err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, err + out)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "control_stop")
        self.assertEqual(status["active_children"], [])

    # ---- failures, retirement, interruption ------------------------------------------------------------

    def test_failure_retirement_all_workers_failed_and_unknown_cost(self):
        project, _ = self.make_project()
        self.write_config({"fail": True})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "0",
            "--retire-after", "2", "--retry-delay-s", "0.05", "--heartbeat-s", "0.2",
        ], timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "all_workers_failed")
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["rounds"], {"attempts_started": 2, "attempts_completed": 0,
                                            "attempts_failed": 2})
        self.assertEqual(status["best"]["attempt"], "000")
        self.assertEqual(status["active_children"], [])
        self.assertAlmostEqual(status["spend"]["delegates_usd"], 0.0)
        self.assertEqual(status["spend"]["reserved_usd"], 0.0)
        self.assertTrue(status["spend"]["unknown_cost"])
        ledger = self.read_ledger(project)
        self.assertEqual(len(ledger), 3)
        self.assertEqual(ledger[0]["decision"], "baseline")
        self.assertEqual(ledger[1]["attempt"], "001")
        self.assertEqual(ledger[1]["decision"], "invalid")
        self.assertIn("fake failure", ledger[1]["error"])
        self.assertEqual(ledger[2]["attempt"], "002")
        self.assertEqual(ledger[2]["decision"], "invalid")
        self.assertFalse(ledger[2]["best_improved"])
        self.assertIn("retired", proc.stdout)
        self.assertIn("final: status=stopped message=all_workers_failed", proc.stdout)
        self.assertFalse((project / "research" / "attempts" / "003").exists())
        for number in ("001", "002"):
            self.assertTrue((project / "research" / "attempts" / number / "record.json").is_file())

    def test_success_after_failure_resets_worker_failure_counter(self):
        project, _ = self.make_project()
        self.write_config({"fail_attempts": [1, 3], "step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "3",
            "--retire-after", "2", "--retry-delay-s", "0.05", "--heartbeat-s", "0.2",
        ], timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertNotIn("retired", proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "max_attempts")
        self.assertEqual(status["rounds"], {"attempts_started": 3, "attempts_completed": 1,
                                            "attempts_failed": 2})
        self.assertEqual(status["best"]["metric"], 2.0)
        self.assertEqual(status["best"]["attempt"], "002")
        ledger = {row["attempt"]: row for row in self.read_ledger(project)}
        self.assertEqual(ledger["001"]["decision"], "invalid")
        self.assertEqual(ledger["002"]["decision"], "keep")
        self.assertEqual(ledger["003"]["decision"], "invalid")

    def test_sigterm_stops_and_kills_children(self):
        project, _ = self.make_project()
        self.write_config({"sleep": 5.0, "cost_usd": 0.1})
        proc = self.start_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--attempt-timeout", "15", "--heartbeat-s", "0.2",
        ])
        try:
            status_path = project / "research" / "status.json"
            active = wait_until(
                lambda: (lambda s: s["active_children"] and s["active_children"][0].get("pid") and s)(
                    self.read_json(status_path)),
                timeout=10, what="active child")
            child_pid = active["active_children"][0]["pid"]
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, err + out)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "interrupted")
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["active_children"], [])
        self.assertIn("final: status=stopped message=interrupted", out)
        wait_until(lambda: not self._pid_alive(child_pid), timeout=5, what="child process gone")
        self.assertAlmostEqual(status["heartbeat_at"], status["updated_at"], places=3)

    def test_hours_time_budget_stops(self):
        project, _ = self.make_project()
        self.write_config({"sleep": 0.15, "step": 1.0, "cost_usd": 0.1})
        # Use the local scorer and a few seconds of budget so baseline and the first admission
        # fit comfortably even on a loaded machine.
        env = self.make_env()
        env.pop("REAL_FREEHAND", None)
        proc = subprocess.run(self.runner_cmd(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "0",
            "--hours", "0.001", "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ]), env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "time_budget")
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["active_children"], [])
        rounds = status["rounds"]
        self.assertEqual(rounds["attempts_started"], rounds["attempts_completed"] + rounds["attempts_failed"])
        self.assertGreaterEqual(rounds["attempts_started"], 1)


    # ---- resume and spec budgets -----------------------------------------------------------------------

    def test_resume_preserves_state_and_continues_numbering(self):
        project, _ = self.make_project()
        research = project / "research"
        research.mkdir()
        control_text = json.dumps({"version": 1, "revision": 4, "pause": False, "stop": False,
                                   "reason": None, "advice": ["keep going"]})
        (research / "control.json").write_text(control_text, encoding="utf-8")
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        first = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        status1 = self.read_status(project)
        self.assertEqual(status1["message"], "max_attempts")
        self.assertEqual(status1["best"]["metric"], 2.0)
        self.assertEqual(status1["best"]["attempt"], "001")
        run_id = status1["run_id"]
        baseline_record = (research / "attempts" / "000" / "record.json").read_bytes()
        attempt1_record = (research / "attempts" / "001" / "record.json").read_bytes()
        ledger1 = self.read_ledger(project)
        self.assertEqual([row["attempt"] for row in ledger1], ["000", "001"])
        self.calls.write_text("", encoding="utf-8")
        second = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "3", "--resume",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        self.assertNotIn("baseline 000", second.stdout)
        status2 = self.read_status(project)
        self.assertEqual(status2["run_id"], run_id)
        self.assertEqual(status2["status"], "stopped")
        self.assertEqual(status2["phase"], "idle")
        self.assertEqual(status2["message"], "max_attempts")
        self.assertEqual(status2["rounds"], {"attempts_started": 3, "attempts_completed": 3,
                                             "attempts_failed": 0})
        self.assertEqual(status2["best"]["metric"], 4.0)
        self.assertEqual(status2["best"]["attempt"], "003")
        self.assertAlmostEqual(status2["spend"]["delegates_usd"], 0.3, places=6)
        self.assertEqual(status2["spend"]["reserved_usd"], 0.0)
        self.assertEqual(status2["active_children"], [])
        self.assertEqual((research / "attempts" / "000" / "record.json").read_bytes(),
                         baseline_record)
        self.assertEqual((research / "attempts" / "001" / "record.json").read_bytes(),
                         attempt1_record)
        self.assertTrue((research / "attempts" / "002" / "record.json").is_file())
        self.assertTrue((research / "attempts" / "003" / "record.json").is_file())
        self.assertFalse((research / "attempts" / "004").exists())
        ledger2 = self.read_ledger(project)
        self.assertEqual([row["attempt"] for row in ledger2], ["000", "001", "002", "003"])
        self.assertEqual(ledger2[1], ledger1[1])
        self.assertEqual((research / "best" / "artifact.txt").read_text(encoding="utf-8"),
                         "4.0\n")
        self.assertEqual((research / "control.json").read_text(encoding="utf-8"), control_text)
        calls = [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sorted(call["attempt"] for call in calls if call["cmd"] == "delegate"),
                         ["002", "003"])

    def test_resume_missing_status_reconstructs_from_ledger_and_best(self):
        project, _ = self.make_project()
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        first = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        research = project / "research"
        (research / "status.json").unlink()
        ledger_path = research / "ledger.jsonl"
        with open(ledger_path, "a", encoding="utf-8") as handle:
            handle.write("not json at all\n")
        second = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "2", "--resume",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "max_attempts")
        self.assertEqual(status["rounds"], {"attempts_started": 2, "attempts_completed": 2,
                                            "attempts_failed": 0})
        self.assertEqual(status["best"]["metric"], 3.0)
        self.assertEqual(status["best"]["attempt"], "002")
        self.assertEqual(status["best"]["artifact"]["copy"], "research/best/artifact.txt")
        self.assertAlmostEqual(status["spend"]["delegates_usd"], 0.2, places=6)
        self.assertEqual(status["spend"]["reserved_usd"], 0.0)
        self.assertTrue((research / "attempts" / "002" / "record.json").is_file())
        self.assertFalse((research / "attempts" / "003").exists())
        rows = []
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        self.assertEqual([row["attempt"] for row in rows], ["000", "001", "002"])
        self.assertEqual(sum(1 for row in rows if row["attempt"] == "000"), 1)
        self.assertEqual((research / "best" / "artifact.txt").read_text(encoding="utf-8"),
                         "3.0\n")

    def test_spec_max_cost_usd_enforced_without_overshoot(self):
        project, _ = self.make_project(budget={"max_cost_usd": 0.15})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--attempt-cost-usd", "0.1", "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "max_cost_usd")
        self.assertEqual(status["rounds"], {"attempts_started": 1, "attempts_completed": 1,
                                            "attempts_failed": 0})
        self.assertAlmostEqual(status["spend"]["delegates_usd"], 0.1, places=6)
        self.assertEqual(status["spend"]["reserved_usd"], 0.0)
        self.assertEqual(status["best"]["attempt"], "001")
        self.assertFalse((project / "research" / "attempts" / "002").exists())
        ledger = self.read_ledger(project)
        self.assertEqual([row["attempt"] for row in ledger], ["000", "001"])

    def test_spec_max_cost_usd_below_attempt_cost_admits_zero(self):
        project, _ = self.make_project(budget={"max_cost_usd": 0.05})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--attempt-cost-usd", "0.1", "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "max_cost_usd")
        self.assertEqual(status["rounds"], {"attempts_started": 0, "attempts_completed": 0,
                                            "attempts_failed": 0})
        self.assertEqual(status["spend"]["delegates_usd"], 0.0)
        self.assertEqual(status["spend"]["reserved_usd"], 0.0)
        self.assertEqual(status["best"]["attempt"], "000")
        self.assertFalse((project / "research" / "attempts" / "001").exists())
        ledger = self.read_ledger(project)
        self.assertEqual([row["attempt"] for row in ledger], ["000"])

    def test_spec_deadline_in_past_stops_without_attempts(self):
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        for raw_deadline in ("2020-01-01T00:00:00Z", time.time() - 60):
            project, _ = self.make_project(budget={"deadline": raw_deadline})
            proc = self.run_runner(project, [
                "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
                "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
            ], timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            status = self.read_status(project)
            self.assertEqual(status["status"], "stopped", raw_deadline)
            self.assertEqual(status["message"], "deadline")
            self.assertEqual(status["rounds"], {"attempts_started": 0, "attempts_completed": 0,
                                                "attempts_failed": 0})
            self.assertFalse((project / "research" / "attempts" / "001").exists())
            ledger = self.read_ledger(project)
            self.assertEqual([row["attempt"] for row in ledger], ["000"])

    def test_spec_max_wall_clock_s_tiny_stops_time_budget(self):
        project, _ = self.make_project(budget={"max_wall_clock_s": 0.000001})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "time_budget")
        self.assertEqual(status["rounds"], {"attempts_started": 0, "attempts_completed": 0,
                                            "attempts_failed": 0})
        self.assertFalse((project / "research" / "attempts" / "001").exists())

    def test_cli_hours_tiny_stops_time_budget(self):
        project, _ = self.make_project()
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--hours", "0.000001", "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "time_budget")
        self.assertEqual(status["rounds"], {"attempts_started": 0, "attempts_completed": 0,
                                            "attempts_failed": 0})
        self.assertFalse((project / "research" / "attempts" / "001").exists())

    def test_budget_validation_exit_2(self):
        project, spec_path = self.make_project()
        self.write_config({})
        base = json.loads(spec_path.read_text(encoding="utf-8"))
        cases = [
            ({"max_cost_usd": -1}, "max_cost_usd"),
            ({"max_cost_usd": "0.5"}, "max_cost_usd"),
            ({"max_cost_usd": True}, "max_cost_usd"),
            ({"deadline": "not-a-date"}, "deadline"),
            ({"deadline": ""}, "deadline"),
            ({"deadline": True}, "deadline"),
            ({"max_wall_clock_s": 0}, "max_wall_clock_s"),
            ({"max_wall_clock_s": -1}, "max_wall_clock_s"),
            ({"max_wall_clock_s": "10"}, "max_wall_clock_s"),
        ]
        for patch, needle in cases:
            spec = json.loads(json.dumps(base))
            spec["budget"] = dict(spec.get("budget") or {})
            spec["budget"].update(patch)
            (project / "bad-budget.json").write_text(json.dumps(spec), encoding="utf-8")
            proc = self.run_runner(project, ["--spec", "bad-budget.json"])
            self.assertEqual(proc.returncode, 2, f"{patch}: {proc.stderr}")
            self.assertIn(needle, proc.stderr.lower())
            self.assertFalse((project / "research" / "status.json").exists())

    # ---- local git versioning --------------------------------------------------------------------------

    def test_git_default_run_branches_worktrees_and_status(self):
        project, _ = self.make_project(max_rounds=2)
        # Initialize the project's own git repository and record its state before the run.
        env = self.make_env()
        subprocess.run(["git", "init", "-q", str(project)], check=True, env=env)
        subprocess.run(["git", "-C", str(project), "add", "artifact.txt", "eval.py", "goal-spec.json"],
                       check=True, env=env)
        subprocess.run(["git", "-C", str(project), "-c", "user.name=Project",
                        "-c", "user.email=project@local", "commit", "-q", "-m", "initial"],
                       check=True, env=env)
        project_branch = subprocess.run(
            ["git", "-C", str(project), "branch", "--show-current"],
            capture_output=True, text=True, check=True, env=env).stdout.strip()
        project_head = subprocess.run(
            ["git", "-C", str(project), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=env).stdout.strip()
        project_git_before = self.snapshot_tree(project / ".git")
        # Default step=1: baseline 1, attempt 001 -> 2 (keep), attempt 002 -> 3 (keep).
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "2",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(proc.stderr.strip(), "")
        repo = project / "research" / "git" / "repo.git"
        self.assertTrue(repo.is_dir())
        self.assertEqual(self.git_bare(project, ["remote"]).stdout.strip(), "")
        branches = self.git_branches(project)
        self.assertEqual(branches, {"goal/baseline", "goal/best", "goal/attempt-001",
                                    "goal/attempt-002"})
        ledger = self.read_ledger(project)
        self.assertEqual([row["attempt"] for row in ledger], ["000", "001", "002"])
        base_row, row1, row2 = ledger
        self.assertEqual(base_row["git"]["branch"], "goal/baseline")
        self.assertEqual(base_row["git"]["repo"], "research/git/repo.git")
        self.assertIsNone(base_row["git"]["parent"])
        self.assertEqual(base_row["git"]["diffstat"], "")
        base_sha = base_row["git"]["commit"]
        self.assertEqual(base_sha, self.git_bare(project, ["rev-parse", "goal/baseline"]).stdout.strip())
        self.assertEqual(row1["decision"], "keep")
        self.assertEqual(row2["decision"], "keep")
        self.assertEqual(row1["git"]["branch"], "goal/attempt-001")
        self.assertEqual(row1["git"]["parent"], base_sha)
        self.assertEqual(row2["git"]["branch"], "goal/attempt-002")
        self.assertEqual(row2["git"]["parent"], row1["git"]["commit"])
        self.assertTrue(row1["git"]["diffstat"])
        self.assertTrue(row2["git"]["diffstat"])
        self.assertIn("artifact.txt", row1["git"]["diffstat"])
        self.assertEqual(row1["git"]["changed_files"], ["artifact.txt"])
        self.assertEqual(self.git_bare(project, ["rev-parse", "goal/best"]).stdout.strip(),
                         row2["git"]["commit"])
        status = self.read_status(project)
        self.assertEqual(status["git"]["repo"], "research/git/repo.git")
        self.assertEqual(status["git"]["baseline"], base_sha)
        self.assertEqual(status["git"]["best"],
                         {"branch": "goal/best", "commit": row2["git"]["commit"]})
        self.assertEqual(status["best"]["git"],
                         {"repo": "research/git/repo.git", "branch": "goal/best",
                          "commit": row2["git"]["commit"], "attempt_branch": "goal/attempt-002"})
        self.assertEqual(status["best"]["attempt"], "002")
        self.assertEqual(self.read_json(project / "research" / "attempts" / "001" / "record.json")["git"],
                         row1["git"])
        self.assertEqual(self.read_json(project / "research" / "attempts" / "000" / "record.json")["git"],
                         base_row["git"])
        for attempt_id, expected_branch, expected_value in (
                ("001", "goal/attempt-001", "2.0\n"), ("002", "goal/attempt-002", "3.0\n")):
            work = project / "research" / "attempts" / attempt_id / "work"
            self.assertEqual(self.git_work(work, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip(),
                             expected_branch)
            self.assertEqual(self.git_work(work, ["status", "--porcelain"]).stdout, "")
            self.assertEqual((work / "artifact.txt").read_text(encoding="utf-8"), expected_value)
        self.assertEqual(self.snapshot_tree(project / ".git"), project_git_before)
        self.assertEqual(subprocess.run(
            ["git", "-C", str(project), "branch", "--show-current"],
            capture_output=True, text=True, check=True, env=env).stdout.strip(), project_branch)
        self.assertEqual(subprocess.run(
            ["git", "-C", str(project), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=env).stdout.strip(), project_head)

    def test_git_discard_and_failure_keep_attempt_branches_and_best(self):
        project, _ = self.make_project(max_rounds=3)
        # baseline 1.0; 001 -> 0.5 (discard), 002 -> 2.0 (keep), 003 -> 0.25 (discard).
        self.write_config({"values": {"1": 0.5, "2": 2.0, "3": 0.25}, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "3",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(proc.stderr.strip(), "")
        ledger = self.read_ledger(project)
        rows = {row["attempt"]: row for row in ledger}
        self.assertEqual(rows["001"]["decision"], "discard")
        self.assertEqual(rows["002"]["decision"], "keep")
        self.assertEqual(rows["003"]["decision"], "discard")
        self.assertEqual(self.git_bare(project, ["rev-parse", "goal/best"]).stdout.strip(),
                         rows["002"]["git"]["commit"])
        self.assertNotEqual(rows["001"]["git"]["commit"], rows["002"]["git"]["commit"])
        self.assertNotEqual(rows["003"]["git"]["commit"], rows["002"]["git"]["commit"])
        for attempt_id in ("001", "002", "003"):
            branch = f"goal/attempt-{attempt_id}"
            self.assertIn(branch, self.git_branches(project))
            self.assertEqual(self.git_bare(project, ["rev-parse", branch]).stdout.strip(),
                             rows[attempt_id]["git"]["commit"])
        status = self.read_status(project)
        self.assertEqual(status["best"]["attempt"], "002")
        self.assertEqual(status["best"]["git"]["attempt_branch"], "goal/attempt-002")

        # A delegate failure also commits an (allow-empty) attempt commit and leaves best alone.
        fail_project, _ = self.make_project(max_rounds=1)
        self.write_config({"fail": True, "cost_usd": 0.1})
        fail_proc = self.run_runner(fail_project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(fail_proc.returncode, 0, fail_proc.stderr + fail_proc.stdout)
        fail_ledger = self.read_ledger(fail_project)
        fail_rows = {row["attempt"]: row for row in fail_ledger}
        self.assertEqual(fail_rows["001"]["decision"], "invalid")
        fail_git = fail_rows["001"]["git"]
        self.assertEqual(fail_git["branch"], "goal/attempt-001")
        self.assertEqual(fail_git["parent"], fail_rows["000"]["git"]["commit"])
        self.assertTrue(fail_git["commit"])
        self.assertIn("goal/attempt-001", self.git_branches(fail_project))
        self.assertEqual(self.git_bare(fail_project, ["rev-parse", "goal/attempt-001"]).stdout.strip(),
                         fail_git["commit"])
        self.assertEqual(self.git_bare(fail_project, ["rev-parse", "goal/best"]).stdout.strip(),
                         fail_rows["000"]["git"]["commit"])
        self.assertIn("failed", self.git_bare(
            fail_project, ["log", "-1", "--format=%s", fail_git["commit"]]).stdout)
        fail_status = self.read_status(fail_project)
        self.assertEqual(fail_status["best"]["attempt"], "000")
        self.assertEqual(fail_status["best"]["git"]["commit"], fail_rows["000"]["git"]["commit"])
        fail_record = self.read_json(
            fail_project / "research" / "attempts" / "001" / "record.json")
        self.assertEqual(fail_record["git"], fail_git)

    def test_git_custom_prefix_disabled_mode_and_validation(self):
        project, _ = self.make_project(max_rounds=1, versioning={"branch_prefix": "exp/run-"})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.git_branches(project),
                         {"exp/run-baseline", "exp/run-best", "exp/run-attempt-001"})
        status = self.read_status(project)
        self.assertEqual(status["best"]["git"]["branch"], "exp/run-best")
        self.assertEqual(status["best"]["git"]["attempt_branch"], "exp/run-attempt-001")
        self.assertEqual(self.read_ledger(project)[1]["git"]["branch"], "exp/run-attempt-001")

        shutil.rmtree(project / "research", ignore_errors=True)
        disabled_project, _ = self.make_project(max_rounds=1, versioning={"git": False})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        disabled_proc = self.run_runner(disabled_project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(disabled_proc.returncode, 0, disabled_proc.stderr + disabled_proc.stdout)
        self.assertEqual(disabled_proc.stderr.strip(), "")
        self.assertFalse((disabled_project / "research" / "git").exists())
        disabled_status = self.read_status(disabled_project)
        self.assertNotIn("git", disabled_status)
        self.assertEqual(disabled_status["best"]["metric"], 2.0)
        work = disabled_project / "research" / "attempts" / "001" / "work"
        self.assertFalse((work / ".git").exists())
        self.assertEqual((work / "artifact.txt").read_text(encoding="utf-8"), "2.0\n")
        self.assertTrue((disabled_project / "research" / "best" / "artifact.txt").is_file())

        shutil.rmtree(project / "research", ignore_errors=True)
        val_project, spec_path = self.make_project()
        self.write_config({})
        base_spec = json.loads(spec_path.read_text(encoding="utf-8"))
        cases = [
            {"git": "yes"},
            {"push": "no"},
            {"push": True},
            {"branch_prefix": ""},
            {"branch_prefix": "-bad"},
            {"branch_prefix": "/bad"},
            {"branch_prefix": "bad/"},
            {"branch_prefix": "bad//x"},
            {"branch_prefix": "bad..x"},
            {"branch_prefix": "bad prefix"},
            {"branch_prefix": 123},
            "not-an-object",
        ]
        for versioning in cases:
            spec = json.loads(json.dumps(base_spec))
            spec["versioning"] = versioning
            (val_project / "bad-versioning.json").write_text(json.dumps(spec), encoding="utf-8")
            bad_proc = self.run_runner(val_project, ["--spec", "bad-versioning.json"])
            self.assertEqual(bad_proc.returncode, 2, f"{versioning}: {bad_proc.stderr}")
            self.assertIn("versioning", bad_proc.stderr.lower())
            self.assertFalse((val_project / "research" / "status.json").exists())

    def test_git_resume_preserves_repo_and_continues_from_best(self):
        project, _ = self.make_project(max_rounds=2)
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        first = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        ledger1 = self.read_ledger(project)
        row1 = ledger1[1]
        base_sha = ledger1[0]["git"]["commit"]
        attempt1_sha = row1["git"]["commit"]
        record1 = (project / "research" / "attempts" / "001" / "record.json").read_bytes()
        work1 = project / "research" / "attempts" / "001" / "work"
        work1_before = self.snapshot_tree(work1)
        second = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "2", "--resume",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        self.assertEqual(second.stderr.strip(), "")
        self.assertNotIn("baseline 000", second.stdout)
        ledger2 = self.read_ledger(project)
        self.assertEqual([row["attempt"] for row in ledger2], ["000", "001", "002"])
        self.assertEqual(ledger2[1], row1)
        row2 = ledger2[2]
        self.assertEqual(row2["decision"], "keep")
        self.assertEqual(row2["git"]["branch"], "goal/attempt-002")
        self.assertEqual(row2["git"]["parent"], attempt1_sha)
        self.assertEqual(self.git_bare(project, ["rev-parse", "goal/baseline"]).stdout.strip(), base_sha)
        self.assertEqual(self.git_bare(project, ["rev-parse", "goal/attempt-001"]).stdout.strip(),
                         attempt1_sha)
        self.assertEqual(self.git_bare(project, ["rev-parse", "goal/best"]).stdout.strip(),
                         row2["git"]["commit"])
        self.assertEqual(self.git_branches(project),
                         {"goal/baseline", "goal/best", "goal/attempt-001", "goal/attempt-002"})
        self.assertTrue(work1.is_dir())
        self.assertEqual(self.snapshot_tree(work1), work1_before)
        self.assertEqual((project / "research" / "attempts" / "001" / "record.json").read_bytes(),
                         record1)
        status = self.read_status(project)
        self.assertEqual(status["git"]["baseline"], base_sha)
        self.assertEqual(status["git"]["best"]["commit"], row2["git"]["commit"])
        self.assertEqual(status["best"]["git"]["attempt_branch"], "goal/attempt-002")

    def test_git_resume_missing_repo_reinitializes_from_snapshot(self):
        project, _ = self.make_project(max_rounds=2)
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        first = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        shutil.rmtree(project / "research" / "git")
        second = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "2", "--resume",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        ledger = self.read_ledger(project)
        row2 = ledger[-1]
        self.assertEqual(row2["attempt"], "002")
        self.assertEqual(row2["git"]["branch"], "goal/attempt-002")
        self.assertIn("goal/attempt-002", self.git_branches(project))
        new_base = self.git_bare(project, ["rev-parse", "goal/baseline"]).stdout.strip()
        self.assertEqual(row2["git"]["parent"], new_base)
        status = self.read_status(project)
        self.assertIn("re-initialized", str(status.get("last_error") or "") + json.dumps(status.get("git")))


    # ---- rules and ignored budgets ---------------------------------------------------------------------

    def test_brief_has_rules_section_default_and_custom(self):
        project, _ = self.make_project(max_rounds=1, brief_text="Raw brief line.\nKeep it simple.")
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        brief = (project / "research" / "attempts" / "001" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("## Rules", brief)
        self.assertIn("- Do not talk to other competitors.", brief)
        self.assertIn("Raw brief line.\nKeep it simple.", brief)

        project2, _ = self.make_project(
            max_rounds=1, brief_text="Custom brief body.",
            rules=["Never use outside data.", "Do not talk to other competitors."])
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc2 = self.run_runner(project2, [
            "--spec", "goal-spec.json", "--workers", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc2.returncode, 0, proc2.stderr + proc2.stdout)
        brief2 = (project2 / "research" / "attempts" / "001" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("## Rules", brief2)
        self.assertIn("- Never use outside data.", brief2)
        self.assertEqual(brief2.count("- Do not talk to other competitors."), 1)
        self.assertIn("Custom brief body.", brief2)

        project3, _ = self.make_project(max_rounds=1, rules=["Only one rule."])
        proc3 = self.run_runner(project3, [
            "--spec", "goal-spec.json", "--workers", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=60)
        self.assertEqual(proc3.returncode, 0, proc3.stderr + proc3.stdout)
        brief3 = (project3 / "research" / "attempts" / "001" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("- Only one rule.", brief3)
        self.assertIn("- Do not talk to other competitors.", brief3)

    def test_rules_and_autonomy_validation_exit_2(self):
        project, spec_path = self.make_project()
        self.write_config({})
        base = json.loads(spec_path.read_text(encoding="utf-8"))
        cases = [
            ({"rules": "no"}, "rules"),
            ({"rules": ["ok", ""]}, "rules"),
            ({"rules": ["ok", 3]}, "rules"),
            ({"autonomy": "yes"}, "autonomy"),
            ({"autonomy": {"until_achieved": "yes"}}, "until_achieved"),
            ({"autonomy": {"ignore_budgets": "yes"}}, "ignore_budgets"),
            ({"autonomy": {"ignore_budgets": 1}}, "ignore_budgets"),
        ]
        for patch, needle in cases:
            spec = json.loads(json.dumps(base))
            spec.update(patch)
            (project / "bad.meta.json").write_text(json.dumps(spec), encoding="utf-8")
            proc = self.run_runner(project, ["--spec", "bad.meta.json"])
            self.assertEqual(proc.returncode, 2, f"{patch}: {proc.stderr}")
            self.assertIn(needle, proc.stderr.lower())
            self.assertFalse((project / "research" / "status.json").exists())

    def test_ignore_budgets_defaults_true_with_until_achieved_and_skips_spec_budgets(self):
        project, _ = self.make_project(
            target=3.0,
            budget={"max_rounds": 1, "max_cost_usd": 0.05,
                    "deadline": "2020-01-01T00:00:00Z", "max_wall_clock_s": 0.000001},
            autonomy={"until_achieved": True})
        self.write_config({"step": 1.0, "cost_usd": 0.1, "sleep": 0.05})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1",
            "--attempt-cost-usd", "0.1", "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "achieved")
        self.assertEqual(status["achieved_by"], "check")
        self.assertEqual(status["rounds"]["attempts_started"], 2)
        self.assertEqual(status["best"]["metric"], 3.0)
        self.assertEqual(status["best"]["attempt"], "002")

    def test_ignore_budgets_false_honors_spec_budgets(self):
        project, _ = self.make_project(
            budget={"max_cost_usd": 0.05, "max_rounds": 5},
            autonomy={"until_achieved": True, "ignore_budgets": False})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--attempt-cost-usd", "0.1", "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "max_cost_usd")
        self.assertEqual(status["rounds"]["attempts_started"], 0)

        project2, _ = self.make_project(
            max_rounds=1, autonomy={"until_achieved": True, "ignore_budgets": False})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc2 = self.run_runner(project2, [
            "--spec", "goal-spec.json", "--workers", "1",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=30)
        self.assertEqual(proc2.returncode, 0, proc2.stderr + proc2.stdout)
        status2 = self.read_status(project2)
        self.assertEqual(status2["status"], "stopped")
        self.assertEqual(status2["message"], "max_attempts")
        self.assertEqual(status2["rounds"]["attempts_started"], 1)

        project3, _ = self.make_project(
            budget={"deadline": "2020-01-01T00:00:00Z"},
            autonomy={"until_achieved": True, "ignore_budgets": False})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc3 = self.run_runner(project3, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "5",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=30)
        self.assertEqual(proc3.returncode, 0, proc3.stderr + proc3.stdout)
        status3 = self.read_status(project3)
        self.assertEqual(status3["status"], "stopped")
        self.assertEqual(status3["message"], "deadline")
        self.assertEqual(status3["rounds"]["attempts_started"], 0)

    def test_ignore_budgets_keeps_cli_max_attempts_and_hours(self):
        project, _ = self.make_project(
            budget={"max_rounds": 1}, autonomy={"until_achieved": True})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc = self.run_runner(project, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "2",
            "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        status = self.read_status(project)
        self.assertEqual(status["status"], "stopped")
        self.assertEqual(status["message"], "max_attempts")
        self.assertEqual(status["rounds"]["attempts_started"], 2)

        project2, _ = self.make_project(
            budget={"max_cost_usd": 0.01}, autonomy={"until_achieved": True})
        self.write_config({"step": 1.0, "cost_usd": 0.1})
        proc2 = self.run_runner(project2, [
            "--spec", "goal-spec.json", "--workers", "1", "--max-attempts", "10",
            "--hours", "0.000001", "--heartbeat-s", "0.2", "--retry-delay-s", "0.05",
        ], timeout=30)
        self.assertEqual(proc2.returncode, 0, proc2.stderr + proc2.stdout)
        status2 = self.read_status(project2)
        self.assertEqual(status2["status"], "stopped")
        self.assertEqual(status2["message"], "time_budget")
        self.assertEqual(status2["rounds"]["attempts_started"], 0)

    # ---- helper units ----------------------------------------------------------------------------------

    def test_helper_parse_json_copy_and_sanitize(self):
        from freehand import goal_runner as module
        noisy = 'not json\n{"type":"other","x":1}\n{"type":"subagent_result","ok":true}\n{"type":"other"}\n'
        self.assertEqual(module.parse_last_json_object(noisy, type_filter="subagent_result"),
                         {"type": "subagent_result", "ok": True})
        self.assertIsNone(module.parse_last_json_object('prefix {"ok": true} suffix', type_filter="nope"))
        self.assertEqual(module.sanitize_inline("a\x00b\nc", 10), "a b c")
        self.assertLessEqual(len(module.sanitize_inline("x" * 50, 10)), 10)
        self.assertTrue(math.isfinite(module._fmt_num(1.0) == "1"))

        src = self.tmp / "copy_src"
        (src / ".git").mkdir(parents=True)
        (src / ".git" / "config").write_text("x", encoding="utf-8")
        (src / "node_modules" / "pkg").mkdir(parents=True)
        (src / "node_modules" / "pkg" / "a.js").write_text("x", encoding="utf-8")
        (src / "research" / "attempts" / "001").mkdir(parents=True)
        (src / "research" / "attempts" / "001" / "skip.txt").write_text("x", encoding="utf-8")
        (src / "research" / "status.json").write_text("{}", encoding="utf-8")
        (src / "research" / "keep.txt").write_text("keep", encoding="utf-8")
        (src / "sub").mkdir()
        (src / "sub" / "file.txt").write_text("data", encoding="utf-8")
        dest = self.tmp / "copy_dest"
        module.copy_project(src, dest, [src / "research" / "status.json",
                                        src / "research" / "attempts"])
        self.assertTrue((dest / "research" / "keep.txt").is_file())
        self.assertTrue((dest / "sub" / "file.txt").is_file())
        self.assertFalse((dest / ".git").exists())
        self.assertFalse((dest / "node_modules").exists())
        self.assertFalse((dest / "research" / "status.json").exists())
        self.assertFalse((dest / "research" / "attempts").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
