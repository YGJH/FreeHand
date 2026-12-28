"""Offline audit verification and markdown reporting for `/goal` runs."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

from freehand import cli, goal, session


def _write_script(project: Path, name: str, body: str) -> str:
    path = project / name
    path.write_text(body, encoding="utf-8")
    return f'"{sys.executable}" "{path}"'


def _evaluator(project: Path) -> str:
    return _write_script(project, "eval.py", (
        "import json, os\n"
        "from pathlib import Path\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n"
    ))


def _spec(evaluate: str, *, validator: str | None = None, frozen: list[str] | None = None,
          runner: dict | None = None, target: float | None = None) -> dict:
    success: dict = {
        "evaluate": evaluate,
        "metric_key": "score",
        "direction": "max",
        "artifact": "artifact.txt",
        "min_delta": 1e-9,
        "repeats": 1,
        "timeout_s": 10,
        "frozen_files": frozen or [],
    }
    if validator:
        success["validator"] = validator
    if target is not None:
        success["target"] = target
    spec = {
        "version": 2,
        "objective": "raise the score",
        "success": success,
        "budget": {},
        "review": {"every": None, "allow_achieved": False, "stall_rounds": None},
    }
    if runner:
        spec["runner"] = runner
    return spec


def _project(tmp_path: Path, name: str = "work", artifact: str = "1.0") -> Path:
    project = tmp_path / name / "project"
    project.mkdir(parents=True, exist_ok=True)
    (project / "artifact.txt").write_text(artifact, encoding="utf-8")
    (project / "frozen.txt").write_text("frozen", encoding="utf-8")
    return project


def _valid_session(tmp_path: Path, name: str = "base", *, frozen: bool = False) -> tuple[Path, Path, Path]:
    project = _project(tmp_path, name)
    validator = _write_script(project, "validate.py", (
        "import os, sys\n"
        "from pathlib import Path\n"
        "sys.exit(1 if Path(os.environ['GOAL_ARTIFACT']).read_text().strip() == 'bad' else 0)\n"
    ))
    spec = _spec(_evaluator(project), validator=validator,
                 frozen=["frozen.txt"] if frozen else None)
    spec_path = project / "spec.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    session_dir = tmp_path / name / "session"
    session_dir.mkdir(parents=True, exist_ok=True)
    goal.start_spec(session_dir, spec_path, cwd=project)
    artifact = project / "artifact.txt"
    for value in ("0.5", "2.0", "2.0", "bad"):
        artifact.write_text(value, encoding="utf-8")
        goal.advance(session_dir)
    return session_dir, project, spec_path


def _records(session_dir: Path) -> list[dict]:
    root = session_dir / ".state" / "goal" / "attempts"
    return [json.loads(path.read_text()) for path in sorted(root.glob("*/record.json"))]


def _write_ledger(session_dir: Path, rows: list[dict]) -> None:
    path = session_dir / ".state" / "goal" / "ledger.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _read_ledger(session_dir: Path) -> list[dict]:
    path = session_dir / ".state" / "goal" / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _update_round(session_dir: Path, attempt: str, **changes) -> None:
    rows = _read_ledger(session_dir)
    for row in rows:
        if row.get("attempt") == attempt:
            row.update(changes)
    _write_ledger(session_dir, rows)
    record_path = session_dir / ".state" / "goal" / "attempts" / attempt / "record.json"
    record = json.loads(record_path.read_text())
    record.update(changes)
    record_path.write_text(json.dumps(record), encoding="utf-8")


def _runner_fixture(tmp_path: Path, name: str = "runner") -> tuple[Path, Path, Path, Path]:
    project = _project(tmp_path, name)
    evaluator = _evaluator(project)
    runner = {
        "command": "echo hi", "attach_only": True,
        "status_file": "research/status.json", "control_file": "research/control.json",
        "ledger_file": "research/ledger.jsonl", "pid_file": "research/runner.pid",
        "log_file": "research/runner.log", "poll_s": 1, "stale_s": 300,
    }
    spec = _spec(evaluator, runner=runner)
    spec_path = project / "spec.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    session_dir = tmp_path / name / "session"
    session_dir.mkdir(parents=True, exist_ok=True)
    goal.start_spec(session_dir, spec_path, cwd=project)
    state = goal.status(session_dir)
    spec_snapshot = state["spec"]
    run_dir = project / "research"
    attempts = run_dir / "attempts"
    artifact = project / "artifact.txt"
    rows: list[dict] = []
    best: dict | None = None
    seen_fps: list[tuple[str, str]] = []
    values = [("000", "1.0", "baseline", None, True),
              ("001", "2.0", "keep", {"attempt": "000", "round": 0}, True),
              ("002", "2.0", "discard", {"attempt": "001", "round": 1}, False),
              ("003", "bad", "invalid", {"attempt": "001", "round": 1}, False)]
    duplicate = None
    for index, (attempt_n, value, decision, parent, improved) in enumerate(values):
        artifact.write_text(value, encoding="utf-8")
        attempt_dir = attempts / attempt_n
        ev = goal.evaluate_spec(spec_snapshot, project, attempt_dir)
        metric = ev.get("metric")
        valid = bool(ev.get("valid"))
        fingerprint = ev.get("fingerprint")
        duplicate = None
        if valid and fingerprint:
            duplicate = next((a for a, fp in seen_fps if fp == fingerprint), None)
        if fingerprint:
            seen_fps.append((attempt_n, fingerprint))
        delta = None
        if valid and best is not None and metric is not None:
            delta = metric - best["metric"]
        row = {
            "attempt": attempt_n, "round": index, "decision": decision, "parent": parent,
            "valid": valid, "metric": metric, "error": ev.get("error"),
            "fingerprint": fingerprint, "duplicate_of": duplicate,
            "best_improved": improved, "delta": delta, "artifact": ev.get("artifact"),
        }
        if decision == "keep":
            best = {"attempt": attempt_n, "round": index, "metric": metric,
                    "fingerprint": fingerprint}
        rows.append(row)
        record = dict(row)
        record["eval_file"] = f"eval-{attempt_n}.json"
        (attempt_dir / "record.json").write_text(json.dumps(record), encoding="utf-8")
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "ledger.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    best_attempt = best["attempt"]
    source_copy = attempts / best_attempt / "artifact.txt"
    best_copy = run_dir / "best" / "artifact.txt"
    best_copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_copy, best_copy)
    best_artifact = {
        "path": "artifact.txt", "exists": True,
        "sha256": hashlib.sha256(best_copy.read_bytes()).hexdigest(),
        "size": best_copy.stat().st_size, "copy": "research/best/artifact.txt",
    }
    state = goal.status(session_dir)
    state["stops"] = 3
    state["no_progress_rounds"] = 2
    state["best"] = {"attempt": best["attempt"], "round": best["round"],
                     "metric": best["metric"], "fingerprint": best["fingerprint"],
                     "artifact": best_artifact}
    goal.write(session_dir, state)
    status = {
        "version": 1, "status": "running", "phase": "evaluating",
        "rounds": {"attempts_started": 4, "attempts_completed": 3, "attempts_failed": 1},
        "best": {"metric": best["metric"], "round": best["round"], "attempt": best["attempt"]},
        "no_progress_rounds": 2,
        "message": "running", "ledger_file": "research/ledger.jsonl",
    }
    (run_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
    return session_dir, project, spec_path, run_dir


def test_verify_and_report_session_mode(tmp_path):
    session_dir, project, _ = _valid_session(tmp_path)
    result = goal.verify(session_dir)
    assert result["ok"] is True and result["mode"] == "session"
    assert result["attempts"] == 5 and result["rounds"] == 4
    assert result["best"] == {"attempt": "002", "round": 2, "metric": 2.0}
    assert result["issues"] == [] and result["frozen_changed"] == []
    assert result["ledger"] == str(session_dir / ".state" / "goal" / "ledger.jsonl")
    assert result["attempts_dir"] == str(session_dir / ".state" / "goal" / "attempts")

    text = goal.report(session_dir)
    assert "# Goal report" in text and "raise the score" in text
    assert f"**Rules:** {goal.DEFAULT_RULE}" in text
    assert "**Mode:** session" in text and "**Verification:** OK" in text
    assert "| 002 | 2 | keep | true | 2.0 |" in text
    assert "**Best:** 2.0 at round 2 (attempt 002)" in text
    assert goal.report_path(session_dir) == session_dir / ".state" / "goal" / "report.md"
    written = goal.report(session_dir, write=True)
    path = session_dir / ".state" / "goal" / "report.md"
    assert path.read_text(encoding="utf-8") == written == text


def test_verify_runner_mode_with_status_records_and_best_copy(tmp_path):
    session_dir, project, _, run_dir = _runner_fixture(tmp_path)
    result = goal.verify(session_dir)
    assert result["ok"] is True, result["issues"]
    assert result["mode"] == "runner" and result["attempts"] == 4 and result["rounds"] == 3
    assert result["best"] == {"attempt": "001", "round": 1, "metric": 2.0}
    assert result["ledger"] == str(project / "research" / "ledger.jsonl")
    assert result["attempts_dir"] == str(project / "research" / "attempts")
    assert result["status"]["status"] == "running"
    text = goal.report(session_dir)
    assert "**Mode:** runner" in text and "runner $0.00 (delegates $0.00" in text
    assert goal.report_path(session_dir) == run_dir / "report.md"
    goal.report(session_dir, write=True)
    assert (run_dir / "report.md").read_text(encoding="utf-8") == text


def test_verify_legacy_and_no_goal_and_report_is_readable(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert goal.verify(empty) == {"ok": False, "mode": None, "attempts": 0, "rounds": 0,
                                  "best": None, "issues": ["No goal is set."]}
    assert "No goal is set." in goal.report(empty)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    goal.start(legacy, "finish the report")
    state = goal.status(legacy)
    state["stops"] = 2
    goal.write(legacy, state)
    assert goal.verify(legacy) == {"ok": True, "legacy": True, "mode": "legacy", "attempts": 0,
                                   "rounds": 2, "best": None, "issues": []}
    text = goal.report(legacy)
    assert "finish the report" in text and "**Mode:** legacy" in text
    assert "**Verification:** OK" in text


def test_verify_detects_ledger_decision_best_stops_and_no_progress_tampering(tmp_path):
    session_dir, _, _ = _valid_session(tmp_path, "decision")
    _update_round(session_dir, "002", decision="discard")
    result = goal.verify(session_dir)
    assert result["ok"] is False
    assert any("decision mismatch at attempt 002" in issue for issue in result["issues"])

    session_dir2, _, _ = _valid_session(tmp_path, "best")
    state = goal.status(session_dir2)
    state["best"]["metric"] = 99.0
    state["stops"] = 5
    state["no_progress_rounds"] = 0
    goal.write(session_dir2, state)
    result2 = goal.verify(session_dir2)
    joined = "\n".join(result2["issues"])
    assert "state best mismatch" in joined
    assert "stops mismatch" in joined
    assert "no_progress_rounds mismatch" in joined


def test_verify_detects_duplicate_record_and_ledger_json_tampering(tmp_path):
    session_dir, _, _ = _valid_session(tmp_path, "duplicate")
    _update_round(session_dir, "003", duplicate_of="000")
    result = goal.verify(session_dir)
    assert any("duplicate_of mismatch at attempt 003" in issue for issue in result["issues"])

    session_dir2, _, _ = _valid_session(tmp_path, "record")
    record_path = session_dir2 / ".state" / "goal" / "attempts" / "001" / "record.json"
    record = json.loads(record_path.read_text())
    record["metric"] = 9.5
    record_path.write_text(json.dumps(record), encoding="utf-8")
    result2 = goal.verify(session_dir2)
    assert any("ledger/record mismatch at attempt 001" in issue for issue in result2["issues"])

    session_dir3, _, _ = _valid_session(tmp_path, "missing")
    (session_dir3 / ".state" / "goal" / "attempts" / "001" / "record.json").unlink()
    result3 = goal.verify(session_dir3)
    joined3 = "\n".join(result3["issues"])
    assert "attempt record missing: 001/record.json" in joined3
    assert "ledger/record attempt count mismatch" in joined3

    session_dir4, _, _ = _valid_session(tmp_path, "badline")
    ledger = session_dir4 / ".state" / "goal" / "ledger.jsonl"
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write("{not json\n")
    result4 = goal.verify(session_dir4)
    assert any("invalid ledger line:" in issue for issue in result4["issues"])


def test_verify_detects_artifact_copy_and_frozen_file_tampering(tmp_path):
    session_dir, _, _ = _valid_session(tmp_path, "artifact")
    (session_dir / ".state" / "goal" / "attempts" / "002" / "artifact.txt").unlink()
    result = goal.verify(session_dir)
    assert any("artifact copy missing: attempts/002/artifact.txt" in issue for issue in result["issues"])

    session_dir2, _, _ = _valid_session(tmp_path, "artifact-sha")
    copy = session_dir2 / ".state" / "goal" / "attempts" / "002" / "artifact.txt"
    copy.write_text("tampered", encoding="utf-8")
    result2 = goal.verify(session_dir2)
    assert any("artifact copy sha256 mismatch" in issue for issue in result2["issues"])

    session_dir3, project3, _ = _valid_session(tmp_path, "frozen", frozen=True)
    assert goal.verify(session_dir3)["ok"] is True
    (project3 / "frozen.txt").write_text("changed", encoding="utf-8")
    result3 = goal.verify(session_dir3)
    assert result3["ok"] is False and result3["frozen_changed"] == ["frozen.txt"]
    assert any("frozen file changed: frozen.txt" in issue for issue in result3["issues"])


def test_verify_detects_final_and_reviewer_gate_tampering(tmp_path):
    session_dir, _, _ = _valid_session(tmp_path, "final")
    state = goal.status(session_dir)
    state["achieved"] = True
    state["active"] = False
    state["achieved_by"] = "final"
    goal.write(session_dir, state)
    root = session_dir / ".state" / "goal"
    (root / "final.started").write_text("1\n", encoding="utf-8")
    assert any("final.json is missing" in issue for issue in goal.verify(session_dir)["issues"])
    (root / "final.json").write_text(json.dumps({"passed": False, "metric": 2.0}),
                                     encoding="utf-8")
    result = goal.verify(session_dir)
    assert any("achieved_by final but final evaluation did not pass" in issue
               for issue in result["issues"])

    session_dir2, _, _ = _valid_session(tmp_path, "reviewer")
    state2 = goal.status(session_dir2)
    state2["achieved"] = True
    state2["active"] = False
    state2["achieved_by"] = "reviewer"
    goal.write(session_dir2, state2)
    result2 = goal.verify(session_dir2)
    assert any("allow_achieved" in issue for issue in result2["issues"])


def test_verify_runner_detects_status_and_best_artifact_tampering(tmp_path):
    session_dir, project, _, run_dir = _runner_fixture(tmp_path, "runner-running")
    status_path = run_dir / "status.json"
    status = json.loads(status_path.read_text())
    status["rounds"]["attempts_completed"] = 2
    status["no_progress_rounds"] = 1
    status_path.write_text(json.dumps(status), encoding="utf-8")
    result = goal.verify(session_dir)
    joined = "\n".join(result["issues"])
    assert "rounds.attempts_completed" in joined
    assert "no_progress_rounds mismatch" in joined

    session_dir2, project2, _, run_dir2 = _runner_fixture(tmp_path, "runner-copy")
    (run_dir2 / "best" / "artifact.txt").unlink()
    result2 = goal.verify(session_dir2)
    assert any("artifact copy missing: research/best/artifact.txt" in issue
               for issue in result2["issues"])


def test_report_shows_git_branch_commit_when_ledger_has_git(tmp_path):
    session_dir, project, _, run_dir = _runner_fixture(tmp_path)
    ledger_path = run_dir / "ledger.jsonl"
    rows = [json.loads(line) for line in ledger_path.read_text().splitlines() if line.strip()]
    commits = {"000": "a" * 40, "001": "b" * 40, "002": "c" * 40, "003": "d" * 40}
    for row in rows:
        attempt = row["attempt"]
        git = {"repo": "research/git/repo.git", "branch": f"goal/attempt-{attempt}",
               "commit": commits[attempt], "parent": None, "diffstat": "1 file changed"}
        if attempt == "000":
            git["branch"] = "goal/baseline"
        row["git"] = git
        record_path = run_dir / "attempts" / attempt / "record.json"
        record = json.loads(record_path.read_text())
        record["git"] = git
        record_path.write_text(json.dumps(record), encoding="utf-8")
    ledger_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    state = goal.status(session_dir)
    state["runner"]["git"] = {"repo": "research/git/repo.git", "baseline": commits["000"],
                              "best": {"branch": "goal/best", "commit": commits["002"]}}
    # status.json is also checked by runner verification for stops/no_progress, not git.
    goal.write(session_dir, state)
    result = goal.verify(session_dir)
    assert result["ok"] is True, result["issues"]
    text = goal.report(session_dir)
    assert "**Git:** research/git/repo.git" in text
    assert "goal/best@" + commits["002"][:10] in text
    assert "| Git |" in text
    assert "goal/attempt-001@" + commits["001"][:10] in text


def test_goal_cli_verify_and_report_json_write_and_exit_codes(isolated_home, tmp_path, capsys):
    project = _project(tmp_path, "cli")
    spec_path = project / "spec.json"
    spec_path.write_text(json.dumps(_spec(_evaluator(project))), encoding="utf-8")
    session.save_setting("api_base", "http://127.0.0.1:9")
    d = session.create(project, interactive=False)
    goal.start_spec(d, spec_path, cwd=project)

    rc = cli.main(["goal", "verify", d.name])
    assert rc == 0 and "OK (mode=session" in capsys.readouterr().out
    rc = cli.main(["goal", "verify", d.name, "--json"])
    output = json.loads(capsys.readouterr().out)
    assert rc == 0 and output["ok"] is True and output["attempts"] == 1

    rc = cli.main(["goal", "report", d.name, "--json", "--write"])
    data = json.loads(capsys.readouterr().out)
    path = Path(data["path"])
    assert rc == 0 and data["verification"]["ok"] is True
    assert path == d / ".state" / "goal" / "report.md" and path.is_file()
    assert path.read_text(encoding="utf-8") == data["report"]
    assert "**Verification:** OK" in data["report"]

    rc = cli.main(["--json", "goal", "report", d.name, "--write"])
    data2 = json.loads(capsys.readouterr().out)
    assert rc == 0 and data2["path"] == str(path)

    rc = cli.main(["goal", "report", d.name, "--write"])
    captured = capsys.readouterr()
    assert rc == 0 and "# Goal report" in captured.out
    assert "Wrote " in captured.err and str(path) in captured.err

    state = goal.status(d)
    state["best"]["metric"] = 123.0
    goal.write(d, state)
    rc = cli.main(["goal", "verify", d.name])
    assert rc == 1 and "FAIL:" in capsys.readouterr().out
    rc = cli.main(["goal", "verify", d.name, "--json"])
    data3 = json.loads(capsys.readouterr().out)
    assert rc == 1 and data3["ok"] is False

    rc = cli.main(["goal", "verify", "nope", "--json"])
    assert rc == 2 and "session_not_found" in capsys.readouterr().out
    rc = cli.main(["goal", "report", "nope", "--json"])
    assert rc == 2 and "session_not_found" in capsys.readouterr().out

    empty = session.create(tmp_path / "empty-project", interactive=False)
    rc = cli.main(["goal", "verify", empty.name, "--json"])
    data4 = json.loads(capsys.readouterr().out)
    assert rc == 1 and data4["issues"] == ["No goal is set."]
    rc = cli.main(["goal", "report", empty.name])
    assert rc == 0 and "No goal is set." in capsys.readouterr().out
