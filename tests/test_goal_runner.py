"""External runner supervision for /goal specs: validation, sync, lifecycle, CLI and interfaces."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from fakes import FakeResponses, say
from freehand import cli, goal, session
from repl_driver import wait_until


def _write_script(project: Path, name: str, body: str) -> str:
    path = project / name
    path.write_text(body, encoding="utf-8")
    return f'"{sys.executable}" "{path}"'


def _base_spec(evaluate: str = "true") -> dict:
    return {
        "version": 2,
        "objective": "run the research loop",
        "success": {
            "evaluate": evaluate,
            "metric_key": "score",
            "direction": "max",
            "artifact": None,
            "target": None,
            "min_delta": 1e-9,
            "repeats": 1,
            "timeout_s": 10,
            "frozen_files": [],
        },
        "budget": {},
        "review": {"every": None, "allow_achieved": False, "stall_rounds": None},
    }


def _runner_spec(command: str = "true", **runner) -> dict:
    spec = _base_spec()
    block: dict = {"command": command}
    block.update(runner)
    spec["runner"] = block
    return spec


def _write_spec(project: Path, spec: dict, name: str = "goal-spec.json") -> Path:
    path = project / name
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def _project(tmp_path: Path, name: str = "project") -> Path:
    project = tmp_path / name
    project.mkdir(parents=True, exist_ok=True)
    return project


def _runner_state(tmp_path: Path, project: Path, **spec_changes) -> tuple[Path, dict]:
    spec = _runner_spec("true", attach_only=True)
    for key, value in spec_changes.items():
        if isinstance(value, dict) and isinstance(spec.get(key), dict):
            spec[key].update(value)
        else:
            spec[key] = value
    spec_path = _write_spec(project, spec, "runner-spec.json")
    d = session.create(project, interactive=False)
    state = goal.start_spec(d, spec_path, cwd=project)
    return d, state


def _status(project: Path, **fields) -> None:
    data = {
        "version": 1,
        "status": "running",
        "phase": "attempting",
        "heartbeat_at": time.time(),
        "rounds": {"attempts_started": 0, "attempts_completed": 0, "attempts_failed": 0},
        "last_eval": None,
        "no_progress_rounds": 0,
        "spend": {"delegates_usd": 0.0, "orchestrator_usd": 0.0, "reserved_usd": 0.0,
                  "unknown_cost": False},
        "message": "",
        "last_error": None,
    }
    data.update(fields)
    path = project / "research" / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _control(project: Path) -> dict:
    return json.loads((project / "research" / "control.json").read_text(encoding="utf-8"))


def test_runner_spec_validation_defaults_and_paths(tmp_path):
    project = _project(tmp_path)
    spec_path = _write_spec(project, _runner_spec("echo hi", extra_key=1))
    spec = goal.load_spec(spec_path, project)
    runner = spec["runner"]
    assert runner == {
        "command": "echo hi", "attach_only": False,
        "status_file": "research/status.json", "control_file": "research/control.json",
        "ledger_file": "research/ledger.jsonl", "pid_file": "research/runner.pid",
        "log_file": "research/runner.log", "poll_s": 10.0, "stale_s": 300.0,
    }
    custom = goal.load_spec(
        _write_spec(project, _runner_spec("echo hi", ledger_file="./research/custom.jsonl"), "custom.json"),
        project)
    assert custom["runner"]["ledger_file"] == "research/custom.jsonl"
    plain = goal.load_spec(_write_spec(project, _base_spec(), "plain.json"), project)
    assert plain["runner"] is None
    assert plain["rules"] == [goal.DEFAULT_RULE]
    assert plain["autonomy"] == {"until_achieved": False, "needs_human_pauses": True,
                                 "ignore_budgets": False}

    for bad in ({}, {"command": ""}, {"command": 3}, {"command": "x", "attach_only": "yes"},
                {"command": "x", "poll_s": 0}, {"command": "x", "poll_s": -1},
                {"command": "x", "stale_s": 0}, {"command": "x", "poll_s": "10"},
                {"command": "x", "poll_s": True}, {"command": "x", "stale_s": float("inf")},
                {"command": "x", "status_file": "/tmp/status.json"},
                {"command": "x", "control_file": "../control.json"},
                {"command": "x", "ledger_file": "/tmp/ledger.jsonl"},
                {"command": "x", "ledger_file": "../ledger.jsonl"},
                {"command": "x", "log_file": "../escape.log"}):
        path = _write_spec(project, {"version": 2, "objective": "x", "runner": bad,
                                     "success": _base_spec()["success"]}, "bad.json")
        with pytest.raises(goal.GoalError):
            goal.load_spec(path, project)


def test_evaluate_spec_returns_metric_valid_and_fingerprint(tmp_path):
    project = _project(tmp_path)
    (project / "artifact.txt").write_text("2.5", encoding="utf-8")
    evaluator = _write_script(project, "eval.py", (
        "import json, os\nfrom pathlib import Path\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n"
    ))
    spec_data = _base_spec(evaluator)
    spec_data["success"]["artifact"] = "artifact.txt"
    spec = goal.load_spec(_write_spec(project, spec_data), project)
    result = goal.evaluate_spec(spec, project, tmp_path / "attempt")
    assert result["valid"] is True and result["metric"] == 2.5
    assert result["fingerprint"] and result["artifact"]["path"] == "artifact.txt"
    assert (tmp_path / "attempt" / "artifact.txt").is_file()


def test_start_spec_runner_launches_detached_records_pid_control_and_log(tmp_path):
    project = _project(tmp_path)
    (project / "frozen.txt").write_text("keep", encoding="utf-8")
    marker = project / "eval_ran.txt"
    evaluator = _write_script(project, "eval.py", (
        "from pathlib import Path\nPath('eval_ran.txt').write_text('yes')\nprint('{\"score\": 1}')\n"
    ))
    script = _write_script(project, "runner.py", (
        "import json, os, time\nfrom pathlib import Path\n"
        "print('runner started', flush=True)\n"
        "research = Path('research')\nresearch.mkdir(exist_ok=True)\n"
        "now = time.time()\n"
        "status = {'version': 1, 'status': 'running', 'phase': 'attempting', 'heartbeat_at': now,\n"
        "          'updated_at': now, 'rounds': {'attempts_started': 1, 'attempts_completed': 1,\n"
        "          'attempts_failed': 0}, 'best': {'metric': 0.9, 'round': 1, 'attempt': '001'},\n"
        "          'last_eval': {'valid': True, 'metric': 0.9, 'decision': 'keep', 'error': None,\n"
        "          'round': 1}, 'no_progress_rounds': 0,\n"
        "          'spend': {'delegates_usd': 1.2, 'orchestrator_usd': 0.0, 'reserved_usd': 0.25,\n"
        "          'unknown_cost': False}, 'message': 'running', 'ledger_file': 'research/ledger.jsonl'}\n"
        "(research / 'status.json').write_text(json.dumps(status))\n"
        "time.sleep(0.2)\n"
    ))
    spec = _runner_spec(script, poll_s=0.02, stale_s=30)
    spec["success"]["frozen_files"] = ["frozen.txt"]
    spec["success"]["evaluate"] = evaluator
    spec_path = _write_spec(project, spec, "runner-spec.json")
    d = session.create(project, interactive=False)
    state = goal.start_spec(d, spec_path, cwd=project)
    assert state["mode"] == "runner" and state["active"] is True
    assert state["best"] is None and state["baseline"] is None and state["stops"] == 0
    assert state["frozen"] == {"frozen.txt": goal._sha256_file(project / "frozen.txt")}
    assert not marker.exists(), "runner mode must not run the baseline/evaluator"
    control = _control(project)
    assert control == {"version": 1, "revision": 0, "pause": False, "stop": False,
                       "reason": None, "advice": []}
    pid_record = json.loads((project / "research" / "runner.pid").read_text(encoding="utf-8"))
    assert isinstance(pid_record["pid"], int) and pid_record["pid"] > 0
    assert isinstance(pid_record["started_at"], (int, float))
    if __import__("os").name != "nt":
        assert pid_record["pgid"] == pid_record["pid"]
    runner = state["runner"]
    assert runner["pid"] == pid_record["pid"] and runner["started_at"] == pid_record["started_at"]
    wait_until(lambda: (project / "research" / "runner.log").exists()
               and "runner started" in (project / "research" / "runner.log").read_text(encoding="utf-8"),
               timeout=5, what="runner output in log file")
    wait_until(lambda: (project / "research" / "status.json").exists(), timeout=5, what="runner status")
    assert not marker.exists()


def test_new_runner_start_resets_stale_stop_control(tmp_path):
    project = _project(tmp_path)
    control = project / "research" / "control.json"
    control.parent.mkdir(parents=True)
    control.write_text(json.dumps({"version": 1, "revision": 9, "pause": True, "stop": True,
                                   "reason": "off", "advice": []}), encoding="utf-8")
    _status(project, status="achieved", message="stale result")
    _write_spec(project, _runner_spec(_write_script(project, "runner.py",
                                                    "import time\ntime.sleep(0.2)\n")),
                "runner-spec.json")
    d = session.create(project, interactive=False)
    goal.start_spec(d, project / "runner-spec.json", cwd=project)
    assert _control(project) == {"version": 1, "revision": 0, "pause": False, "stop": False,
                                 "reason": None, "advice": []}
    assert not (project / "research" / "status.json").exists()


def test_start_spec_attach_only_does_not_launch_and_reads_pid_file(tmp_path):
    project = _project(tmp_path)
    marker = project / "launched.txt"
    command = _write_script(project, "runner.py",
                            "from pathlib import Path\nPath('launched.txt').write_text('yes')\n")
    spec_path = _write_spec(project, _runner_spec(command, attach_only=True), "runner-spec.json")
    d = session.create(project, interactive=False)
    state = goal.start_spec(d, spec_path, cwd=project)
    assert state["runner"]["pid"] is None
    assert not marker.exists() and not (project / "research" / "runner.log").exists()
    assert _control(project)["revision"] == 0

    (project / "research").mkdir(exist_ok=True)
    (project / "research" / "runner.pid").write_text(
        json.dumps({"pid": 4321, "pgid": 4321, "started_at": 1.0}), encoding="utf-8")
    # start a second runner state attached to the recorded pid
    spec_path2 = _write_spec(project, _runner_spec(command, attach_only=True), "runner-spec2.json")
    d3 = session.create(project, interactive=False)
    state2 = goal.start_spec(d3, spec_path2, cwd=project)
    pgid = state2["runner"]["pgid"]
    assert state2["runner"]["pid"] == 4321
    if __import__("os").name != "nt":
        assert pgid == 4321
    assert state2["runner"]["started_at"] >= 1.0
    assert not marker.exists()


def test_sync_runner_updates_state_best_eval_spend_and_present(tmp_path):
    project = _project(tmp_path)
    d, _ = _runner_state(tmp_path, project)
    _status(project, phase="evaluating",
            rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
            best={"metric": 0.9, "round": 2, "attempt": "002", "fingerprint": "abc"},
            last_eval={"valid": True, "metric": 0.9, "decision": "keep", "error": None, "round": 2},
            no_progress_rounds=0,
            spend={"delegates_usd": 1.2, "orchestrator_usd": 0.1, "reserved_usd": 0.25,
                   "unknown_cost": False})
    decision = goal.sync_runner(d, cost_usd=0.0)
    assert decision["action"] == "continue"
    state = goal.status(d)
    assert state["stops"] == 2
    assert state["best"]["metric"] == 0.9 and state["best"]["fingerprint"] == "abc"
    assert state["last_eval"]["decision"] == "keep"
    assert state["no_progress_rounds"] == 0
    assert state["runner"]["phase"] == "evaluating"
    assert state["runner"]["status"] == "running"
    assert state["runner"]["heartbeat_at"] is not None
    assert goal._spent(state, 0.0) == pytest.approx(1.55)
    shown = goal.present(state, cost_usd=0.0)
    assert shown["mode"] == "runner" and shown["runner_status"] == "running"
    assert shown["runner_spend"]["delegates_usd"] == pytest.approx(1.2)
    assert shown["runner_pid"] is None and shown["phase"] == "evaluating"
    assert shown["heartbeat_at"] is not None and shown["cost_usd"] == pytest.approx(1.55)
    assert "runner running" in goal.describe(shown)
    assert "spend $1.55" in goal.describe(shown)
    assert "best 0.9" in goal.describe(shown)

    # Omitting best keeps the last known best; an explicit null clears it.
    _status(project, rounds={"attempts_started": 3, "attempts_completed": 3, "attempts_failed": 0})
    assert goal.sync_runner(d)["action"] == "continue"
    assert goal.status(d)["best"]["metric"] == 0.9
    _status(project, best=None)
    assert goal.sync_runner(d)["action"] == "continue"
    assert goal.status(d)["best"] is None
    # Fallback stops/round when rounds is absent.
    _status(project, round=4, rounds=None)
    assert goal.sync_runner(d)["action"] == "continue"
    assert goal.status(d)["stops"] == 4


@pytest.mark.parametrize("status_value,fields,action,reason,achieved_by", [
    ("achieved", {"message": "all done"}, "achieved", None, "runner"),
    ("achieved", {"achieved_by": "final"}, "achieved", None, "final"),
    ("needs_human", {"message": "pick a lab"}, "paused", "needs_human: pick a lab", None),
    ("paused", {"message": "waiting for data"}, "paused", "waiting for data", None),
    ("paused", {}, "paused", "runner_paused", None),
    ("stopping", {"message": "winding down"}, "stopped", "winding down", None),
    ("stopped", {}, "stopped", "runner_stopped", None),
    ("error", {"message": "boom"}, "stopped", "runner_error: boom", None),
])
def test_sync_runner_maps_terminal_statuses(tmp_path, status_value, fields, action, reason, achieved_by):
    project = _project(tmp_path, name=f"p-{status_value}-{abs(hash(str(fields))) % 10000}")
    d, _ = _runner_state(tmp_path, project)
    _status(project, status=status_value, **fields)
    decision = goal.sync_runner(d, cost_usd=0.0)
    assert decision["action"] == action and decision["message"]
    state = goal.status(d)
    assert state["active"] is False
    if action == "achieved":
        assert state["achieved"] is True and state["achieved_by"] == achieved_by
        assert state["stopped_reason"] is None and state["paused_reason"] is None
    elif action == "paused":
        assert state["achieved"] is False and state["paused_reason"] == reason
    else:
        assert state["achieved"] is False and state["stopped_reason"] == reason


def test_sync_runner_achieved_runs_final_on_best_snapshot_once(tmp_path):
    project = _project(tmp_path)
    (project / "artifact.txt").write_text("5.0", encoding="utf-8")
    eval_script = _write_script(project, "eval.py", (
        "import json, os\nfrom pathlib import Path\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n"
    ))
    final_marker = project / "final_count.txt"
    final_script = _write_script(project, "final.py", (
        "import json, os\nfrom pathlib import Path\n"
        "p = Path(__file__).with_name('final_count.txt')\n"
        "p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1')\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n"
    ))
    spec = _runner_spec("true", attach_only=True)
    spec["success"].update({"evaluate": eval_script, "artifact": "artifact.txt", "target": 2.0})
    spec["final"] = {"evaluate": final_script, "metric_key": "score", "direction": "max",
                     "target": 2.0, "timeout_s": 5}
    spec_path = _write_spec(project, spec, "runner-spec.json")
    d = session.create(project, interactive=False)
    goal.start_spec(d, spec_path, cwd=project)
    # best snapshot is 3.0 while the live project artifact is 5.0; final must use the best snapshot.
    best_dir = project / "research" / "best"
    best_dir.mkdir(parents=True, exist_ok=True)
    (best_dir / "artifact.txt").write_text("3.0", encoding="utf-8")
    import hashlib
    sha = hashlib.sha256(b"3.0").hexdigest()
    state = goal.read(d)
    state["best"] = {"attempt": "002", "round": 2, "metric": 3.0,
                     "artifact": {"path": "artifact.txt", "sha256": sha, "size": 3,
                                  "copy": "research/best/artifact.txt"}}
    goal.write(d, state)
    _status(project, status="achieved", achieved_by="runner", message="runner done",
            best={"metric": 3.0, "round": 2, "attempt": "002"})
    decision = goal.sync_runner(d, cost_usd=0.0)
    assert decision["action"] == "achieved"
    state = goal.status(d)
    assert state["achieved_by"] == "final"
    assert state["final"]["metric"] == 3.0 and state["final"]["passed"] is True
    assert final_marker.read_text(encoding="utf-8") == "1"
    assert _control(project)["stop"] is True and _control(project)["reason"] == "final_passed"
    assert goal.sync_runner(d)["action"] == "none"

    # A failing final target stops as final_failed and cannot rerun.
    project2 = _project(tmp_path, "p2")
    (project2 / "artifact.txt").write_text("1.0", encoding="utf-8")
    eval2 = _write_script(project2, "eval.py", "import json\nprint(json.dumps({'score': 1}))\n")
    final_bad = _write_script(project2, "final.py", "import json\nprint(json.dumps({'score': 0.5}))\n")
    spec2 = _runner_spec("true", attach_only=True)
    spec2["success"].update({"evaluate": eval2, "artifact": "artifact.txt", "target": 1.0})
    spec2["final"] = {"evaluate": final_bad, "metric_key": "score", "direction": "max",
                      "target": 1.0, "timeout_s": 5}
    sp2 = _write_spec(project2, spec2, "runner-spec2.json")
    d2 = session.create(project2, interactive=False)
    goal.start_spec(d2, sp2, cwd=project2)
    _status(project2, status="achieved")
    decision = goal.sync_runner(d2, cost_usd=0.0)
    assert decision["action"] == "stopped"
    state2 = goal.status(d2)
    assert state2["stopped_reason"] == "final_failed" and state2["achieved"] is False
    assert (d2 / ".state" / "goal" / "final.started").exists()


def test_sync_runner_stale_missing_and_warning(tmp_path):
    project = _project(tmp_path)
    d, _ = _runner_state(tmp_path, project)
    decision = goal.sync_runner(d)
    assert decision["action"] == "continue" and "not available yet" in decision["detail"]

    # Heartbeat older than stale_s pauses and writes control stop.
    _status(project, heartbeat_at=time.time() - 1000)
    decision = goal.sync_runner(d)
    assert decision["action"] == "paused"
    state = goal.status(d)
    assert state["active"] is False and state["paused_reason"] == "runner_stale"
    control = _control(project)
    assert control["stop"] is True and control["pause"] is True and control["reason"] == "runner_stale"

    # Missing status file older than stale_s after start also pauses.
    project2 = _project(tmp_path, "p2")
    d2, _ = _runner_state(tmp_path, project2)
    state = goal.read(d2)
    state["runner"]["started_at"] = time.time() - 1000
    goal.write(d2, state)
    decision = goal.sync_runner(d2)
    assert decision["action"] == "paused"
    assert goal.status(d2)["paused_reason"] == "runner_stale"
    assert _control(project2)["stop"] is True

    # Invalid JSON for an old runner is stale too.
    project3 = _project(tmp_path, "p3")
    d3, _ = _runner_state(tmp_path, project3)
    state = goal.read(d3)
    state["runner"]["started_at"] = time.time() - 1000
    goal.write(d3, state)
    bad = project3 / "research" / "status.json"
    bad.parent.mkdir(exist_ok=True)
    bad.write_text("{not json", encoding="utf-8")
    assert goal.sync_runner(d3)["action"] == "paused"


@pytest.mark.parametrize("budget,status_fields,action,reason", [
    ({"max_rounds": 2}, {"rounds": {"attempts_started": 2, "attempts_completed": 2,
                                   "attempts_failed": 0}}, "stopped", "max_rounds"),
    ({"deadline": time.time() - 10}, {}, "stopped", "deadline"),
    ({"max_wall_clock_s": 1}, {}, "stopped", "max_wall_clock_s"),
    ({"max_cost_usd": 1.0}, {"spend": {"delegates_usd": 0.7, "orchestrator_usd": 0.2,
                                      "reserved_usd": 0.2, "unknown_cost": False}},
     "stopped", "max_cost_usd"),
])
def test_sync_runner_budgets_stop_and_write_control(tmp_path, budget, status_fields, action, reason):
    project = _project(tmp_path, name=f"b-{reason}")
    d, _ = _runner_state(tmp_path, project, budget=budget)
    if reason == "max_wall_clock_s":
        state = goal.read(d)
        state["created"] = time.time() - 100
        goal.write(d, state)
    _status(project, **status_fields)
    decision = goal.sync_runner(d, cost_usd=0.0)
    assert decision["action"] == action
    state = goal.status(d)
    assert state["active"] is False and state["stopped_reason"] == reason
    control = _control(project)
    assert control["stop"] is True and control["reason"] == reason


@pytest.mark.parametrize("policy,action,reason", [
    ("notify", "continue", None),
    ("pause", "paused", "no_progress"),
    ("stop", "stopped", "no_progress"),
])
def test_sync_runner_no_progress_policies(tmp_path, policy, action, reason):
    project = _project(tmp_path, name=f"np-{policy}")
    d, _ = _runner_state(tmp_path, project, budget={"max_no_progress_rounds": 2,
                                                    "on_no_progress": policy})
    _status(project, no_progress_rounds=2)
    decision = goal.sync_runner(d, cost_usd=0.0)
    assert decision["action"] == action
    state = goal.status(d)
    if action == "continue":
        assert "No progress" in decision["detail"]
        assert state["active"] is True
    elif action == "paused":
        assert state["paused_reason"] == reason
        control = _control(project)
        assert control["pause"] is True and control["reason"] == reason
        assert control["stop"] is False
    else:
        assert state["stopped_reason"] == reason
        control = _control(project)
        assert control["stop"] is True and control["reason"] == reason


def test_sync_runner_unknown_cost_pauses_only_with_cost_cap(tmp_path):
    project = _project(tmp_path)
    d, _ = _runner_state(tmp_path, project, budget={"max_cost_usd": 5.0})
    unknown = {"delegates_usd": 0.0, "orchestrator_usd": 0.0, "reserved_usd": 1.0, "unknown_cost": True}
    _status(project, spend=unknown)
    decision = goal.sync_runner(d, cost_usd=0.0)
    assert decision["action"] == "paused"
    state = goal.status(d)
    assert state["paused_reason"] == "cost_unknown"
    control = _control(project)
    assert control["stop"] is True and control["reason"] == "cost_unknown"

    project2 = _project(tmp_path, "p2")
    d2, _ = _runner_state(tmp_path, project2)
    _status(project2, spend=unknown)
    assert goal.sync_runner(d2, cost_usd=0.0)["action"] == "continue"
    assert goal.status(d2)["active"] is True


def test_supervise_runner_drives_fake_runner_to_achieved(tmp_path):
    project = _project(tmp_path)
    script = _write_script(project, "runner.py", (
        "import json, time\nfrom pathlib import Path\n"
        "research = Path('research')\nresearch.mkdir(exist_ok=True)\n"
        "sp = research / 'status.json'\ncp = research / 'control.json'\n"
        "def w(status, phase, rounds, best=None, message='', spend=None):\n"
        "    now = time.time()\n"
        "    d = {'version': 1, 'status': status, 'phase': phase, 'heartbeat_at': now,\n"
        "         'updated_at': now, 'rounds': {'attempts_started': rounds,\n"
        "         'attempts_completed': rounds, 'attempts_failed': 0}, 'best': best,\n"
        "         'last_eval': None, 'no_progress_rounds': 0, 'message': message,\n"
        "         'spend': spend or {'delegates_usd': 0.1 * rounds, 'orchestrator_usd': 0.0,\n"
        "         'reserved_usd': 0.0, 'unknown_cost': False}}\n"
        "    sp.write_text(json.dumps(d))\n"
        "w('running', 'attempting', 0)\n"
        "for i in range(1, 4):\n"
        "    time.sleep(0.08)\n"
        "    w('running', 'evaluating', i, best={'metric': 0.5 * i, 'round': i, 'attempt': f'{i:03d}'})\n"
        "time.sleep(0.08)\n"
        "w('achieved', 'idle', 3, best={'metric': 1.5, 'round': 3, 'attempt': '003'},\n"
        "  message='research done', spend={'delegates_usd': 1.0, 'orchestrator_usd': 0.0,\n"
        "  'reserved_usd': 0.0, 'unknown_cost': False})\n"
    ))
    spec = _runner_spec(script, poll_s=0.02, stale_s=30)
    spec_path = _write_spec(project, spec, "runner-spec.json")
    d = session.create(project, interactive=False)
    goal.start_spec(d, spec_path, cwd=project)
    ticks: list[dict] = []
    decision = goal.supervise_runner(
        d, cost_usd=0.0, on_tick=lambda dec, state: ticks.append({"action": dec.get("action"),
                                                                  "stops": state.get("stops")}))
    assert decision["action"] == "achieved"
    assert ticks and ticks[-1]["action"] == "achieved"
    state = goal.status(d)
    assert state["achieved"] is True and state["achieved_by"] == "runner"
    assert state["active"] is False and state["stops"] == 3
    assert state["best"]["metric"] == 1.5
    assert goal._spent(state, 0.0) == pytest.approx(1.0)


def test_supervise_runner_paused_and_interrupted(tmp_path, monkeypatch):
    project = _project(tmp_path)
    script = _write_script(project, "runner.py", (
        "import json, time\nfrom pathlib import Path\n"
        "research = Path('research')\nresearch.mkdir(exist_ok=True)\n"
        "time.sleep(0.08)\n"
        "now = time.time()\n"
        "status = {'version': 1, 'status': 'paused', 'phase': 'idle', 'heartbeat_at': now,\n"
        "          'updated_at': now, 'message': 'waiting for input'}\n"
        "(research / 'status.json').write_text(json.dumps(status))\n"
    ))
    spec_path = _write_spec(project, _runner_spec(script, poll_s=0.02, stale_s=30), "runner-spec.json")
    d = session.create(project, interactive=False)
    goal.start_spec(d, spec_path, cwd=project)
    decision = goal.supervise_runner(d, cost_usd=0.0)
    assert decision["action"] == "paused"
    state = goal.status(d)
    assert state["paused_reason"] == "waiting for input" and state["active"] is False

    project2 = _project(tmp_path, "p2")
    d2, _ = _runner_state(tmp_path, project2)
    _status(project2)
    calls = {"n": 0}

    def interrupt(_seconds):
        calls["n"] += 1
        raise KeyboardInterrupt

    monkeypatch.setattr(goal.time, "sleep", interrupt)
    decision = goal.supervise_runner(d2, cost_usd=0.0)
    assert calls["n"] == 1
    assert decision["action"] == "paused"
    state = goal.status(d2)
    assert state["active"] is False and state["paused_reason"] == "interrupted"
    assert state is not None, "interrupt must pause, not clear"
    control = _control(project2)
    assert control["pause"] is True and control["reason"] == "interrupted"
    assert goal.advance(d2)["action"] == "none"


def test_runner_lifecycle_writes_control_preserves_fields_and_advance_is_none(tmp_path):
    project = _project(tmp_path)
    d, _ = _runner_state(tmp_path, project)
    control_path = project / "research" / "control.json"
    existing = {"version": 1, "revision": 5, "pause": False, "stop": False, "reason": None,
                "advice": ["keep going"], "extra": "kept"}
    control_path.write_text(json.dumps(existing), encoding="utf-8")
    state = goal.pause(d, reason="user_paused")
    assert state["active"] is False and state["paused_reason"] == "user_paused"
    control = _control(project)
    assert control["pause"] is True and control["reason"] == "user_paused"
    assert control["revision"] == 6 and control["advice"] == ["keep going"]
    assert control["extra"] == "kept"

    resumed = goal.resume(d)
    assert resumed["active"] is True and resumed["paused_reason"] is None
    control = _control(project)
    assert control["pause"] is False and control["revision"] == 7
    assert control["advice"] == ["keep going"]
    assert goal.advance(d) == {"action": "none"}

    done = goal.mark_done(d)
    assert done["achieved"] is True and done["achieved_by"] == "human"
    control = _control(project)
    assert control["stop"] is True and control["reason"] == "done"
    assert control["revision"] == 8

    project2 = _project(tmp_path, "p2")
    d2, _ = _runner_state(tmp_path, project2)
    goal.stop(d2)
    assert goal.status(d2) is None
    control = _control(project2)
    assert control["stop"] is True and control["reason"] == "off"
    assert control["revision"] == 1


def _json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]


def test_goal_cli_run_runner_achieved_without_model_config(tmp_path, capsys):
    project = _project(tmp_path)
    script = _write_script(project, "runner.py", (
        "import json, time\nfrom pathlib import Path\n"
        "research = Path('research')\nresearch.mkdir(exist_ok=True)\n"
        "now = time.time()\n"
        "status = {'version': 1, 'status': 'achieved', 'phase': 'idle', 'heartbeat_at': now,\n"
        "          'updated_at': now, 'rounds': {'attempts_started': 1, 'attempts_completed': 1,\n"
        "          'attempts_failed': 0}, 'best': {'metric': 0.9, 'round': 1, 'attempt': '001'},\n"
        "          'last_eval': {'valid': True, 'metric': 0.9, 'decision': 'keep', 'error': None,\n"
        "          'round': 1}, 'no_progress_rounds': 0,\n"
        "          'spend': {'delegates_usd': 1.25, 'orchestrator_usd': 0.0, 'reserved_usd': 0.0,\n"
        "          'unknown_cost': False}, 'message': 'research finished', 'achieved_by': 'runner'}\n"
        "(research / 'status.json').write_text(json.dumps(status))\n"
    ))
    _write_spec(project, _runner_spec(script, poll_s=0.02, stale_s=30), "runner-spec.json")
    rc = cli.main(["goal", "run", "--spec", "runner-spec.json", "--cwd", str(project), "--json"])
    assert rc == 0
    events = _json_lines(capsys.readouterr().out)
    goal_events = [e for e in events if e.get("type") == "goal"]
    assert goal_events and goal_events[-1]["status"] == "achieved"
    assert goal_events[-1]["state"]["mode"] == "runner"
    result = [e for e in events if e.get("type") == "result"][-1]
    assert result["status"] == "achieved" and result["goal"]["achieved"] is True
    assert "usage" in result
    d = Path(result["session"])
    state = goal.status(d)
    assert state["mode"] == "runner" and state["achieved"] is True
    assert state["achieved_by"] == "runner" and state["stops"] == 1
    assert state["best"]["metric"] == 0.9 and state["active"] is False
    assert not (d / "transcript.json").exists() or not json.loads(
        (d / "transcript.json").read_text()).get("items")


def test_goal_cli_run_runner_budget_and_stale_exit_codes(tmp_path, capsys):
    project = _project(tmp_path, "stopped")
    script = _write_script(project, "runner.py", (
        "import json, time\nfrom pathlib import Path\n"
        "research = Path('research')\nresearch.mkdir(exist_ok=True)\n"
        "now = time.time()\n"
        "status = {'version': 1, 'status': 'running', 'phase': 'evaluating', 'heartbeat_at': now,\n"
        "          'updated_at': now, 'rounds': {'attempts_started': 2, 'attempts_completed': 2,\n"
        "          'attempts_failed': 0}}\n"
        "(research / 'status.json').write_text(json.dumps(status))\n"
        "time.sleep(1)\n"
    ))
    spec = _runner_spec(script, poll_s=0.02, stale_s=30)
    spec["budget"] = {"max_rounds": 2}
    _write_spec(project, spec, "runner-spec.json")
    rc = cli.main(["goal", "run", "--spec", "runner-spec.json", "--cwd", str(project), "--json"])
    assert rc == 3
    result = _json_lines(capsys.readouterr().out)[-1]
    assert result["status"] == "stopped" and result["goal"]["stopped_reason"] == "max_rounds"
    assert _control(project)["stop"] is True and _control(project)["reason"] == "max_rounds"

    project2 = _project(tmp_path, "stale")
    stale_script = _write_script(project2, "runner.py", (
        "import json, time\nfrom pathlib import Path\n"
        "research = Path('research')\nresearch.mkdir(exist_ok=True)\n"
        "now = time.time()\n"
        "status = {'version': 1, 'status': 'running', 'phase': 'attempting',\n"
        "          'heartbeat_at': now - 1000, 'updated_at': now - 1000}\n"
        "(research / 'status.json').write_text(json.dumps(status))\n"
        "time.sleep(1)\n"
    ))
    _write_spec(project2, _runner_spec(stale_script, poll_s=0.02, stale_s=30), "runner-spec.json")
    rc = cli.main(["goal", "run", "--spec", "runner-spec.json", "--cwd", str(project2), "--json"])
    assert rc == 4
    result = _json_lines(capsys.readouterr().out)[-1]
    assert result["status"] == "paused" and result["goal"]["paused_reason"] == "runner_stale"
    assert _control(project2)["stop"] is True and _control(project2)["reason"] == "runner_stale"


def test_goal_cli_status_pause_off_and_resume_runner(tmp_path, capsys):
    project = _project(tmp_path)
    d, _ = _runner_state(tmp_path, project, budget={"max_rounds": 10})
    _status(project, phase="evaluating",
            rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
            best={"metric": 1.5, "round": 2, "attempt": "002"},
            spend={"delegates_usd": 1.2, "orchestrator_usd": 0.0, "reserved_usd": 0.25,
                   "unknown_cost": False})
    rc = cli.main(["goal", "status", d.name, "--json"])
    assert rc == 0
    shown = _json_lines(capsys.readouterr().out)[-1]
    assert shown["mode"] == "runner" and shown["runner_status"] == "running"
    assert shown["rounds"] == 2 and shown["best_metric"] == 1.5
    assert shown["runner_spend"]["reserved_usd"] == pytest.approx(0.25)
    assert shown["cost_usd"] == pytest.approx(1.45)
    assert goal.status(d)["stops"] == 2

    rc = cli.main(["goal", "pause", d.name, "--json"])
    assert rc == 0
    control = _control(project)
    assert control["pause"] is True and control["reason"] == "user_paused"

    # Resume a paused runner-mode goal: supervises the runner and makes no model call.
    _status(project, status="achieved", heartbeat_at=time.time(), phase="idle",
            rounds={"attempts_started": 3, "attempts_completed": 3, "attempts_failed": 0},
            best={"metric": 2.0, "round": 3, "attempt": "003"})
    rc = cli.main(["goal", "resume", d.name, "--json"])
    assert rc == 0
    events = _json_lines(capsys.readouterr().out)
    assert events[-1]["type"] == "result" and events[-1]["status"] == "achieved"
    state = goal.status(d)
    assert state["achieved"] is True and state["achieved_by"] == "runner"
    assert state["stops"] == 3 and state["best"]["metric"] == 2.0
    control = _control(project)
    assert control["pause"] is False and control["reason"] is None

    rc = cli.main(["goal", "off", d.name, "--json"])
    assert rc == 0
    assert goal.status(d) is None
    control = _control(project)
    assert control["stop"] is True and control["reason"] == "off"


def test_terminal_runner_spec_does_not_call_model_and_show_resume_use_control(tmp_path):
    import io
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

    project = _project(tmp_path)
    _write_spec(project, _runner_spec("true", attach_only=True), "runner-spec.json")
    _status(project, phase="evaluating",
            rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0},
            best={"metric": 0.5, "round": 1, "attempt": "001"},
            spend={"delegates_usd": 1.5, "orchestrator_usd": 0.0, "reserved_usd": 0.0,
                   "unknown_cost": False})
    main = FakeResponses([[say("unexpected model call")]])
    try:
        session.save_setting("api_base", main.url)
        d = session.create(project, interactive=True)
        console = Console(file=io.StringIO(), width=120)
        app = ui.Interactive(d, project, pt_output=DummyOutput(), console=console)
        state = goal.start_spec(d, "runner-spec.json", cwd=project)
        session.set_goal_prompt(d, True)
        app.agent.load_prompt()
        app.say("Goal runner attached.")
        assert not app.busy and len(main.requests) == 0
        assert "Goal runner attached." in console.file.getvalue()
        assert state["mode"] == "runner" and state["active"] is True

        assert app.handle("/goal") is None
        assert goal.status(d)["stops"] == 1
        output = console.file.getvalue()
        assert "runner running" in output and "best 0.5" in output
        assert len(main.requests) == 0 and not app.busy

        assert app.handle("/goal pause") is None
        assert _control(project)["pause"] is True
        assert goal.status(d)["active"] is False

        assert app.handle("/goal resume") is None
        assert not app.busy and len(main.requests) == 0
        assert goal.status(d)["active"] is True
        assert _control(project)["pause"] is False
        assert "Goal resumed." in console.file.getvalue()
        items = []
        if (d / "transcript.json").exists():
            items = json.loads((d / "transcript.json").read_text()).get("items") or []
        assert not [i for i in items if i.get("role") == "user"]

        _status(project, status="achieved", heartbeat_at=time.time(), phase="idle",
                rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
                best={"metric": 1.0, "round": 2, "attempt": "002"})
        assert app.handle("/goal") is None
        assert goal.status(d)["achieved"] is True
        assert app.handle("/goal off") is None
        assert goal.status(d) is None
        control = _control(project)
        assert control["stop"] is True and control["reason"] == "off"
    finally:
        main.close()


def test_web_runner_spec_start_show_pause_resume_off_without_model_calls(tmp_path):
    from test_server import Client

    project = _project(tmp_path)
    _write_spec(project, _runner_spec("true", attach_only=True), "runner-spec.json")
    _status(project, phase="attempting",
            rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0},
            best={"metric": 0.75, "round": 1, "attempt": "001"},
            spend={"delegates_usd": 2.0, "orchestrator_usd": 0.0, "reserved_usd": 0.5,
                   "unknown_cost": False})
    main = FakeResponses([[say("unexpected model call")]])
    client = Client(project)
    try:
        session.set_trust(client.hub.cwd, True)
        session.save_setting("api_base", main.url)
        sid = client.request("/api/sessions", {})[1]["id"]
        at = f"/api/sessions/{sid}"
        controller = client.hub.controller(sid)
        state_raw = goal.start_spec(controller.dir, "runner-spec.json", cwd=project)
        assert state_raw["mode"] == "runner"
        session.set_goal_prompt(controller.dir, True)
        controller.agent.load_prompt()
        result = {"state": client.request(at)[1]["state"]}
        assert result["state"]["goal"]["mode"] == "runner"
        assert not result["state"]["busy"] and len(main.requests) == 0

        status, shown = client.request(at + "/goal", {"text": ""})
        assert status == 200
        assert shown["goal"]["rounds"] == 1 and shown["goal"]["best_metric"] == 0.75
        assert shown["goal"]["runner_status"] == "running"
        assert shown["goal"]["runner_spend"]["reserved_usd"] == pytest.approx(0.5)
        assert len(main.requests) == 0

        status, paused = client.request(at + "/goal", {"text": "pause"})
        assert status == 200 and paused["message"] == "Goal paused."
        assert _control(project)["pause"] is True
        assert client.request(at)[1]["state"]["goal"]["active"] is False

        status, resumed = client.request(at + "/goal", {"text": "resume"})
        assert status == 200 and resumed["message"] == "Goal resumed."
        state = client.request(at)[1]["state"]
        assert state["goal"]["active"] is True and not state["busy"]
        assert len(main.requests) == 0
        assert _control(project)["pause"] is False

        _status(project, status="achieved", heartbeat_at=time.time(), phase="idle",
                rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
                best={"metric": 1.25, "round": 2, "attempt": "002"})
        status, shown = client.request(at + "/goal", {"text": ""})
        assert status == 200 and shown["goal"]["achieved"] is True
        assert shown["goal"]["achieved_by"] == "runner"

        status, cleared = client.request(at + "/goal", {"text": "off"})
        assert status == 200 and cleared["goal"] is None
        control = _control(project)
        assert control["stop"] is True and control["reason"] == "off"
        assert len(main.requests) == 0
    finally:
        main.close()
        client.close()


def _save_reviewer(reviewer) -> None:
    session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                           "model": "reviewer-model", "auth": "none"})


def _write_runner_ledger(project: Path, rows: list[dict], name: str = "research/ledger.jsonl") -> None:
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")


def test_runner_reviewer_evidence_reads_runner_status_ledger_and_workspace(tmp_path):
    from fake_providers import FakeChat

    project = _project(tmp_path)
    reviewer = FakeChat([
        {"content": '{"verdict":"steer","reason":"try faster","advice":"use a vector"}'},
        {"content": '{"verdict":"continue","reason":"looks fine","advice":""}'},
    ], usage={"prompt_tokens": 1000, "completion_tokens": 50, "cost": 0.25})
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project, review={"every": 2, "allow_achieved": False,
                                                        "stall_rounds": None},
                             directions=["explore alpha", "exploit beta"])
        (project / "artifact.txt").write_text("1.0", encoding="utf-8")
        rows = []
        for i in range(1, 11):
            rows.append({"attempt": f"{i:03d}", "round": i, "worker": f"worker-{i}",
                         "direction": "explore alpha" if i % 2 else "exploit beta",
                         "decision": "keep" if i % 3 == 0 else "discard", "valid": True,
                         "metric": float(i) / 10, "error": None, "fingerprint": f"fp{i}",
                         "duplicate_of": None, "best_improved": i % 3 == 0, "delta": 0.1,
                         "parent": i - 1, "dropped_key": "SHOULD_NOT_APPEAR"})
        _write_runner_ledger(project, rows)
        # The runner ledger is authoritative in runner mode; unrelated session evidence must not be read.
        session_ledger = d / ".state" / "goal" / "ledger.jsonl"
        session_ledger.parent.mkdir(parents=True, exist_ok=True)
        session_ledger.write_text(json.dumps({"attempt": "SECRET_SESSION_LEDGER"}) + "\n", encoding="utf-8")
        (d / "transcript.json").write_text(json.dumps({"items": [
            {"role": "user", "text": "SECRET_TRANSCRIPT"}]}), encoding="utf-8")
        _status(project, rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
                best={"metric": 0.9, "round": 2, "attempt": "002"},
                last_eval={"valid": True, "metric": 0.8, "decision": "discard", "error": "bad fp",
                           "round": 2},
                no_progress_rounds=1,
                spend={"delegates_usd": 1.2, "orchestrator_usd": 0.1, "reserved_usd": 0.25,
                       "unknown_cost": False},
                message="runner message here", last_error="last error here")
        decision = goal.sync_runner(d, cost_usd=0.0)
        assert decision["action"] == "continue"
        assert len(reviewer.requests) == 1
        sent = json.dumps(reviewer.requests[0])
        assert "Supervisor state summary" in sent and "<<<UNTRUSTED_DATA" in sent
        assert "<<<END_UNTRUSTED_DATA>>>" in sent
        assert "run the research loop" in sent and "score (max)" in sent
        assert "Round completed: 2" in sent and "Verified best: 0.9 at round 2" in sent
        assert "No-progress rounds: 1" in sent and "reserved $0.25" in sent
        assert "reviewer $0.00" in sent and "runner message here" in sent
        assert "last error here" in sent and "explore alpha" in sent
        assert "worker-10" in sent and "fp10" in sent and "worker-7" in sent
        assert "worker-6" not in sent and "SHOULD_NOT_APPEAR" not in sent
        assert "Files:" in sent and "artifact.txt" in sent
        assert "SECRET_SESSION_LEDGER" not in sent and "SECRET_TRANSCRIPT" not in sent
        state = goal.status(d)
        assert state["reviews"] == 1 and state["last_review"] == "steer"
        assert state["last_review_round"] == 2
        assert state["reviewer_cost_usd"] == pytest.approx(0.25)
        assert state["review_history"][-1]["applied"] == "continue"
        assert _control(project)["advice"] == ["[round 2] use a vector"]
        shown = goal.present(state, cost_usd=0.0)
        assert shown["cost_usd"] == pytest.approx(1.55 + 0.25)

        # A runner status ledger_file overrides the spec's ledger_file, resolved under the project cwd.
        _write_runner_ledger(project, [{"attempt": "004", "round": 4, "worker": "alt-worker",
                                        "metric": 2.5, "direction": "ALT_DIRECTION"}],
                             name="research/alt-ledger.jsonl")
        _status(project, ledger_file="research/alt-ledger.jsonl",
                rounds={"attempts_started": 4, "attempts_completed": 4, "attempts_failed": 0},
                best={"metric": 1.5, "round": 4, "attempt": "004"})
        assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer.requests) == 2
        alt_sent = json.dumps(reviewer.requests[1])
        assert "alt-worker" in alt_sent and "ALT_DIRECTION" in alt_sent
        assert "worker-10" not in alt_sent
        assert goal.status(d)["reviewer_cost_usd"] == pytest.approx(0.5)
    finally:
        reviewer.close()


def test_runner_review_every_setting_overrides_spec_cadence(tmp_path):
    from fake_providers import FakeChat

    project = _project(tmp_path, "setting-cadence")
    reviewer = FakeChat([{"content": '{"verdict":"continue","reason":"ok","advice":""}'}])
    try:
        _save_reviewer(reviewer)
        session.save_setting("goal_review_every", 3)
        d, _ = _runner_state(tmp_path, project, review={"every": 1, "allow_achieved": False,
                                                        "stall_rounds": None})
        for completed in (1, 2):
            _status(project, rounds={"attempts_started": completed, "attempts_completed": completed,
                                     "attempts_failed": 0})
            assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer.requests) == 0
        _status(project, rounds={"attempts_started": 3, "attempts_completed": 3, "attempts_failed": 0})
        assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer.requests) == 1
        assert goal.status(d)["last_review_round"] == 3
    finally:
        reviewer.close()


def test_runner_reviewer_trigger_schedule_every_and_stall_rounds(tmp_path):
    from fake_providers import FakeChat

    project = _project(tmp_path)
    reviewer = FakeChat([
        {"content": '{"verdict":"continue","reason":"ok","advice":""}'},
        {"content": '{"verdict":"continue","reason":"ok","advice":""}'},
    ])
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project, review={"every": 2, "allow_achieved": False,
                                                        "stall_rounds": None})
        for completed in (1, 2, 2, 3):
            _status(project, rounds={"attempts_started": completed, "attempts_completed": completed,
                                     "attempts_failed": 0})
            assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer.requests) == 1
        state = goal.status(d)
        assert state["last_review_round"] == 2 and state["reviews"] == 1
        _status(project, rounds={"attempts_started": 4, "attempts_completed": 4, "attempts_failed": 0})
        assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer.requests) == 2
        assert goal.status(d)["last_review_round"] == 4
    finally:
        reviewer.close()

    # Explicit every: null disables periodic reviews.
    project2 = _project(tmp_path, "no-periodic")
    reviewer2 = FakeChat([{"content": '{"verdict":"continue","reason":"ok","advice":""}'}])
    try:
        _save_reviewer(reviewer2)
        d2, _ = _runner_state(tmp_path, project2, review={"every": None, "allow_achieved": False,
                                                          "stall_rounds": None})
        for completed in (2, 4):
            _status(project2, rounds={"attempts_started": completed, "attempts_completed": completed,
                                      "attempts_failed": 0})
            assert goal.sync_runner(d2, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer2.requests) == 0 and goal.status(d2)["reviews"] == 0
    finally:
        reviewer2.close()

    # stall_rounds triggers at the no-progress threshold even with periodic reviews disabled.
    project3 = _project(tmp_path, "stall")
    reviewer3 = FakeChat([
        {"content": '{"verdict":"steer","reason":"stuck","advice":"try B"}'},
        {"content": '{"verdict":"continue","reason":"ok","advice":""}'},
    ])
    try:
        _save_reviewer(reviewer3)
        d3, _ = _runner_state(tmp_path, project3, review={"every": None, "allow_achieved": False,
                                                          "stall_rounds": 2})
        _status(project3, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0},
                no_progress_rounds=1)
        assert goal.sync_runner(d3, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer3.requests) == 0
        _status(project3, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0},
                no_progress_rounds=2)
        assert goal.sync_runner(d3, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer3.requests) == 1
        state = goal.status(d3)
        assert state["last_review_round"] == 1 and state["last_review"] == "steer"
        # Same round does not trigger twice.
        assert goal.sync_runner(d3, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer3.requests) == 1
        _status(project3, rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
                no_progress_rounds=2)
        assert goal.sync_runner(d3, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer3.requests) == 1
        _status(project3, rounds={"attempts_started": 3, "attempts_completed": 3, "attempts_failed": 0},
                no_progress_rounds=3)
        assert goal.sync_runner(d3, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer3.requests) == 2
    finally:
        reviewer3.close()


def test_runner_reviewer_does_not_trigger_on_terminal_budget_or_unknown_cost(tmp_path):
    from fake_providers import FakeChat

    # Terminal status.
    project = _project(tmp_path, "terminal")
    reviewer = FakeChat([{"content": '{"verdict":"continue","reason":"ok","advice":""}'}])
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project, review={"every": 1, "allow_achieved": False,
                                                        "stall_rounds": None})
        _status(project, status="achieved", message="done",
                rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0})
        assert goal.sync_runner(d, cost_usd=0.0)["action"] == "achieved"
        assert len(reviewer.requests) == 0 and goal.status(d)["reviews"] == 0
    finally:
        reviewer.close()

    # Budget stop.
    project2 = _project(tmp_path, "budget")
    reviewer2 = FakeChat([{"content": '{"verdict":"continue","reason":"ok","advice":""}'}])
    try:
        _save_reviewer(reviewer2)
        d2, _ = _runner_state(tmp_path, project2, budget={"max_rounds": 1},
                              review={"every": 1, "allow_achieved": False, "stall_rounds": None})
        _status(project2, rounds={"attempts_started": 1, "attempts_completed": 1,
                                  "attempts_failed": 0})
        assert goal.sync_runner(d2, cost_usd=0.0)["action"] == "stopped"
        assert len(reviewer2.requests) == 0 and goal.status(d2)["reviews"] == 0
    finally:
        reviewer2.close()

    # Unknown cost pause with a cost cap.
    project3 = _project(tmp_path, "unknown")
    reviewer3 = FakeChat([{"content": '{"verdict":"continue","reason":"ok","advice":""}'}])
    try:
        _save_reviewer(reviewer3)
        d3, _ = _runner_state(tmp_path, project3, budget={"max_cost_usd": 5.0},
                              review={"every": 1, "allow_achieved": False, "stall_rounds": None})
        _status(project3, rounds={"attempts_started": 1, "attempts_completed": 1,
                                  "attempts_failed": 0},
                spend={"delegates_usd": 0.0, "orchestrator_usd": 0.0, "reserved_usd": 1.0,
                       "unknown_cost": True})
        assert goal.sync_runner(d3, cost_usd=0.0)["action"] == "paused"
        assert len(reviewer3.requests) == 0 and goal.status(d3)["reviews"] == 0
    finally:
        reviewer3.close()

    # Warning-only sync without a status file.
    project4 = _project(tmp_path, "nostatus")
    reviewer4 = FakeChat([{"content": '{"verdict":"continue","reason":"ok","advice":""}'}])
    try:
        _save_reviewer(reviewer4)
        d4, _ = _runner_state(tmp_path, project4, review={"every": 1, "allow_achieved": False,
                                                          "stall_rounds": None})
        decision = goal.sync_runner(d4, cost_usd=0.0)
        assert decision["action"] == "continue" and "not available yet" in decision["detail"]
        assert len(reviewer4.requests) == 0 and goal.status(d4)["reviews"] == 0
    finally:
        reviewer4.close()


def test_runner_reviewer_every_three_continue_steers_control_with_rich_state(tmp_path):
    from fake_providers import FakeChat

    project = _project(tmp_path)
    d, _ = _runner_state(tmp_path, project, review={"every": 3, "allow_achieved": False,
                                                    "stall_rounds": None})
    rich = {
        "verdict": "continue",
        "reason": "still below target",
        "advice": "Try a stronger model family.",
        "opinion": "Current features may be too weak.",
        "suggestions": ["Read discussions", "Add embedding features"],
        "file_state": "artifact.txt unchanged at 1.0",
        "research_state": "best 1.0 after 3 tries",
    }
    reviewer = FakeChat([{"content": json.dumps(rich)}])
    try:
        _save_reviewer(reviewer)
        _status(project, rounds={"attempts_started": 3, "attempts_completed": 3,
                                 "attempts_failed": 0})
        assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer.requests) == 1
        state = goal.status(d)
        assert state["reviews"] == 1 and state["last_review"] == "continue"
        assert state["last_review_round"] == 3
        text = state["advice"]["text"]
        for part in ("Try a stronger model family.", "Opinion: Current features may be too weak.",
                     "Idea: Read discussions",
                     "Idea: Add embedding features"):
            assert part in text
        control = _control(project)
        assert len(control["advice"]) == 1
        assert control["advice"][0].startswith("[round 3] Try a stronger model family.")
        assert "Opinion: Current features may be too weak." in control["advice"][0]
    finally:
        reviewer.close()


def test_runner_reviewer_steer_writes_bounded_control_advice_and_continue(tmp_path):
    from fake_providers import FakeChat

    project = _project(tmp_path)
    reviewer = FakeChat([
        {"content": '{"verdict":"steer","reason":"try faster","advice":"use a vector"}'},
        {"content": '{"verdict":"continue","reason":"looks fine","advice":""}'},
    ], usage={"prompt_tokens": 1000, "completion_tokens": 50, "cost": 0.25})
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project, review={"every": 1, "allow_achieved": False,
                                                        "stall_rounds": None})
        control_path = project / "research" / "control.json"
        existing = {"version": 1, "revision": 5, "pause": False, "stop": False, "reason": None,
                    "advice": ["old a", "old b", "old c", "old d"], "extra": "kept"}
        control_path.write_text(json.dumps(existing), encoding="utf-8")
        _status(project, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0},
                spend={"delegates_usd": 1.0, "orchestrator_usd": 0.0, "reserved_usd": 0.0,
                       "unknown_cost": False})
        decision = goal.sync_runner(d, cost_usd=0.0)
        assert decision["action"] == "continue"
        control = _control(project)
        assert control["advice"] == ["old b", "old c", "old d", "[round 1] use a vector"]
        assert control["revision"] == 6 and control["pause"] is False and control["stop"] is False
        assert control["reason"] is None and control["extra"] == "kept"
        state = goal.status(d)
        assert state["active"] is True and state["reviews"] == 1
        assert state["last_review"] == "steer" and state["last_review_round"] == 1
        assert state["advice"]["round"] == 1 and state["advice"]["text"] == "use a vector"
        assert state["reviewer_cost_usd"] == pytest.approx(0.25)
        entry = state["review_history"][-1]
        assert entry["round"] == 1 and entry["verdict"] == "steer" and entry["applied"] == "continue"
        assert entry["trigger"] == "periodic"
        shown = goal.present(state, cost_usd=0.0)
        assert shown["cost_usd"] == pytest.approx(1.25)

        _status(project, rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
                spend={"delegates_usd": 1.0, "orchestrator_usd": 0.0, "reserved_usd": 0.0,
                       "unknown_cost": False})
        assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        control = _control(project)
        assert control["advice"] == ["old b", "old c", "old d", "[round 1] use a vector"]
        assert control["revision"] == 6
        state = goal.status(d)
        assert state["reviews"] == 2 and state["last_review"] == "continue"
        assert state["last_review_round"] == 2
        assert state["reviewer_cost_usd"] == pytest.approx(0.5)
        assert state["review_history"][-1]["applied"] == "continue"
        assert goal.present(state, cost_usd=0.0)["cost_usd"] == pytest.approx(1.5)
    finally:
        reviewer.close()


@pytest.mark.parametrize("policy,action,paused_reason,stopped_reason,ctl_pause,ctl_stop,ctl_reason", [
    ("notify", "continue", None, None, False, False, None),
    ("pause", "paused", "stalled: no movement", None, True, False, "stalled: no movement"),
    ("stop", "stopped", None, "stalled", False, True, "stalled"),
])
def test_runner_reviewer_stalled_applies_no_progress_policy(
        tmp_path, policy, action, paused_reason, stopped_reason, ctl_pause, ctl_stop, ctl_reason):
    from fake_providers import FakeChat

    project = _project(tmp_path, f"stalled-{policy}")
    reviewer = FakeChat([{"content": '{"verdict":"stalled","reason":"no movement","advice":"change approach"}'}])
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project, budget={"on_no_progress": policy},
                             review={"every": 1, "allow_achieved": False, "stall_rounds": None})
        _status(project, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0})
        decision = goal.sync_runner(d, cost_usd=0.0)
        assert decision["action"] == action
        state = goal.status(d)
        assert state["reviews"] == 1 and state["last_review"] == "stalled"
        assert state["review_history"][-1]["applied"] == (
            "pause" if policy == "pause" else "stop" if policy == "stop" else "continue")
        control = _control(project)
        assert control["advice"] == ["[round 1] change approach"]
        assert control["pause"] is ctl_pause and control["stop"] is ctl_stop
        assert control["reason"] == ctl_reason
        if action == "continue":
            assert state["active"] is True and "stall" in decision.get("detail", "").lower()
            assert state["advice"]["round"] == 1 and state["advice"]["text"] == "change approach"
        elif action == "paused":
            assert state["active"] is False and state["paused_reason"] == paused_reason
        else:
            assert state["active"] is False and state["stopped_reason"] == stopped_reason
    finally:
        reviewer.close()


def test_runner_reviewer_needs_human_pauses_and_writes_control(tmp_path):
    from fake_providers import FakeChat

    project = _project(tmp_path)
    reviewer = FakeChat([{"content": '{"verdict":"needs_human","reason":"need an API key","advice":""}'}])
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project, review={"every": 1, "allow_achieved": False,
                                                        "stall_rounds": None})
        _status(project, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0})
        decision = goal.sync_runner(d, cost_usd=0.0)
        assert decision["action"] == "paused"
        state = goal.status(d)
        assert state["active"] is False and state["achieved"] is False
        assert state["paused_reason"] == "needs_human: need an API key"
        assert state["review_history"][-1]["applied"] == "pause"
        control = _control(project)
        assert control["pause"] is True and control["stop"] is False
        assert control["reason"] == "needs_human: need an API key"
    finally:
        reviewer.close()


def test_runner_reviewer_achieved_override_and_allow_achieved(tmp_path):
    from fake_providers import FakeChat

    # Default allow_achieved false: overridden even when the target is met.
    project = _project(tmp_path, "override-disabled")
    reviewer = FakeChat([{"content": '{"verdict":"achieved","reason":"looks done","advice":""}'}])
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project, success={"target": 5.0},
                             review={"every": 1, "allow_achieved": False, "stall_rounds": None})
        _status(project, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0},
                best={"metric": 5.0, "round": 1, "attempt": "001"})
        decision = goal.sync_runner(d, cost_usd=0.0)
        assert decision["action"] == "continue" and "overridden" in decision.get("detail", "")
        state = goal.status(d)
        assert state["active"] is True and state["achieved"] is False
        assert state["last_review"] == "continue"
        entry = state["review_history"][-1]
        assert entry["verdict"] == "achieved" and entry["override"] == "achieved"
        assert entry["override_reason"] == "reviewer approval is disabled"
        assert entry["applied"] == "continue"
        assert _control(project)["stop"] is False
    finally:
        reviewer.close()

    # allow_achieved true but deterministic target unmet: still overridden.
    project2 = _project(tmp_path, "override-unmet")
    reviewer2 = FakeChat([{"content": '{"verdict":"achieved","reason":"done","advice":""}'}])
    try:
        _save_reviewer(reviewer2)
        d2, _ = _runner_state(tmp_path, project2, success={"target": 5.0},
                              review={"every": 1, "allow_achieved": True, "stall_rounds": None})
        _status(project2, rounds={"attempts_started": 1, "attempts_completed": 1,
                                  "attempts_failed": 0},
                best={"metric": 1.0, "round": 1, "attempt": "001"})
        decision = goal.sync_runner(d2, cost_usd=0.0)
        assert decision["action"] == "continue" and "deterministic target" in decision.get("detail", "")
        state = goal.status(d2)
        assert state["active"] is True and state["achieved"] is False
        entry = state["review_history"][-1]
        assert entry["override_reason"] == "deterministic target is not met"
    finally:
        reviewer2.close()

    # allow_achieved true and the verified best meets the target: achieves via the reviewer.
    project3 = _project(tmp_path, "allow-met")
    reviewer3 = FakeChat([{"content": '{"verdict":"achieved","reason":"done","advice":""}'}])
    try:
        _save_reviewer(reviewer3)
        d3, _ = _runner_state(tmp_path, project3, success={"target": 5.0},
                              review={"every": 1, "allow_achieved": True, "stall_rounds": None})
        _status(project3, rounds={"attempts_started": 1, "attempts_completed": 1,
                                  "attempts_failed": 0},
                best={"metric": 5.0, "round": 1, "attempt": "001"})
        decision = goal.sync_runner(d3, cost_usd=0.0)
        assert decision["action"] == "achieved"
        state = goal.status(d3)
        assert state["achieved"] is True and state["achieved_by"] == "reviewer"
        assert state["active"] is False
        assert state["review_history"][-1]["applied"] == "achieved"
        control = _control(project3)
        assert control["stop"] is True and control["pause"] is False
        assert control["reason"] == "reviewer_achieved"
    finally:
        reviewer3.close()


def test_runner_reviewer_malformed_and_unavailable_continue_with_failures_and_cost(tmp_path):
    from fake_providers import FakeChat

    project = _project(tmp_path)
    reviewer = FakeChat([{"content": "not json at all"}],
                        usage={"prompt_tokens": 1000, "completion_tokens": 50, "cost": 0.25})
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project, review={"every": 1, "allow_achieved": False,
                                                        "stall_rounds": None})
        _status(project, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0})
        decision = goal.sync_runner(d, cost_usd=0.0)
        assert decision["action"] == "continue" and "invalid response" in decision.get("detail", "")
        state = goal.status(d)
        assert state["active"] is True
        assert state["reviewer_failures"] == 1 and state["reviews"] == 0
        assert state["review_retry_round"] == 2
        assert state["last_review"] == "unavailable"
        assert "invalid response" in state["last_review_text"]
        assert state["reviewer_cost_usd"] == pytest.approx(0.25)
        assert state["review_history"][-1]["applied"] == "continue"
    finally:
        reviewer.close()

    # No reviewer configured: counted as a failure, warning shown, deterministic loop continues.
    session.write_settings({})
    project2 = _project(tmp_path, "unavailable")
    d2, _ = _runner_state(tmp_path, project2, review={"every": 1, "allow_achieved": False,
                                                      "stall_rounds": None})
    _status(project2, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0})
    decision = goal.sync_runner(d2, cost_usd=0.0)
    assert decision["action"] == "continue" and "Goal mode is off" in decision.get("detail", "")
    state = goal.status(d2)
    assert state["active"] is True and state["reviewer_failures"] == 1
    assert state["last_review"] == "unavailable"
    assert state["reviewer_cost_usd"] == 0.0
    assert len(state["review_history"]) == 1


def test_runner_reviewer_on_review_callback_runs_before_reviewer_and_supervise_forwards(tmp_path):
    from fake_providers import FakeChat

    project = _project(tmp_path)
    events: list[str] = []

    def respond(_body):
        events.append("model")
        return {"content": '{"verdict":"steer","reason":"stuck","advice":"try B"}'}

    reviewer = FakeChat([respond])
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project, review={"every": 1, "allow_achieved": False,
                                                        "stall_rounds": None})
        _status(project, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0})
        decision = goal.sync_runner(d, cost_usd=0.0, on_review=lambda: events.append("review"))
        assert decision["action"] == "continue"
        assert events == ["review", "model"]
    finally:
        reviewer.close()

    # supervise_runner forwards on_review; the callback moves the runner to a terminal status.
    project2 = _project(tmp_path, "supervise")
    seen: list[str] = []

    def on_review() -> None:
        seen.append("review")
        _status(project2, status="achieved", message="done",
                rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
                best={"metric": 1.0, "round": 2, "attempt": "002"})

    reviewer2 = FakeChat([{"content": '{"verdict":"steer","reason":"stuck","advice":"try C"}'}])
    try:
        _save_reviewer(reviewer2)
        d2, _ = _runner_state(tmp_path, project2, review={"every": 1, "allow_achieved": False,
                                                          "stall_rounds": None},
                              runner={"poll_s": 0.02})
        _status(project2, rounds={"attempts_started": 1, "attempts_completed": 1,
                                  "attempts_failed": 0})
        decision = goal.supervise_runner(d2, cost_usd=0.0, on_review=on_review)
        assert decision["action"] == "achieved"
        assert seen and len(reviewer2.requests) == 1
        assert _control(project2)["advice"] == ["[round 1] try C"]
    finally:
        reviewer2.close()


def test_goal_cli_run_runner_json_emits_reviewing_event_with_reviewer(tmp_path, capsys):
    from fake_providers import FakeChat

    project = _project(tmp_path)
    script = _write_script(project, "runner.py", (
        "import json, time\nfrom pathlib import Path\n"
        "research = Path('research')\nresearch.mkdir(exist_ok=True)\n"
        "def write(status):\n"
        "    now = time.time()\n"
        "    data = {'version': 1, 'status': status, 'phase': 'idle', 'heartbeat_at': now,\n"
        "            'updated_at': now, 'rounds': {'attempts_started': 3, 'attempts_completed': 3,\n"
        "            'attempts_failed': 0}, 'best': {'metric': 0.9, 'round': 3, 'attempt': '003'},\n"
        "            'last_eval': {'valid': True, 'metric': 0.9, 'decision': 'keep',\n"
        "            'error': None, 'round': 3}, 'no_progress_rounds': 0,\n"
        "            'spend': {'delegates_usd': 1.0, 'orchestrator_usd': 0.0,\n"
        "            'reserved_usd': 0.0, 'unknown_cost': False}, 'message': 'round three'}\n"
        "    (research / 'status.json').write_text(json.dumps(data))\n"
        "write('running')\n"
        "deadline = time.time() + 10\n"
        "while time.time() < deadline:\n"
        "    try:\n"
        "        c = json.loads((research / 'control.json').read_text())\n"
        "    except Exception:\n"
        "        c = {}\n"
        "    if any(str(a).startswith('[round 3]') for a in c.get('advice') or []):\n"
        "        break\n"
        "    time.sleep(0.02)\n"
        "write('achieved')\n"
    ))
    spec = _runner_spec(script, poll_s=0.02, stale_s=30)
    spec["review"] = {"every": 3, "allow_achieved": False, "stall_rounds": None}
    _write_spec(project, spec, "runner-spec.json")
    reviewer = FakeChat([{"content": '{"verdict":"steer","reason":"try faster","advice":"use a vector"}'}],
                        usage={"prompt_tokens": 1000, "completion_tokens": 50, "cost": 0.25})
    try:
        _save_reviewer(reviewer)
        rc = cli.main(["goal", "run", "--spec", "runner-spec.json", "--cwd", str(project), "--json"])
        assert rc == 0
        events = _json_lines(capsys.readouterr().out)
        reviewing = [e for e in events
                     if e.get("type") == "goal" and e.get("status") == "reviewing"]
        assert reviewing and len(reviewer.requests) == 1
        assert "reviewer-model" in reviewing[0]["message"]
        assert reviewing[0]["state"]["mode"] == "runner"
        assert reviewing[0]["state"]["rounds"] == 3
        result = [e for e in events if e.get("type") == "result"][-1]
        assert result["status"] == "achieved"
        d = Path(result["session"])
        state = goal.status(d)
        assert state["reviews"] == 1 and state["last_review"] == "steer"
        assert state["reviewer_cost_usd"] == pytest.approx(0.25)
        assert _control(project)["advice"] == ["[round 3] use a vector"]
    finally:
        reviewer.close()


def test_runner_reviewer_until_achieved_continues_needs_human_and_stalled(tmp_path):
    from fake_providers import FakeChat

    project = _project(tmp_path, "auto-human")
    reviewer = FakeChat([{"content": '{"verdict":"needs_human","reason":"need an API key","advice":""}'}])
    try:
        _save_reviewer(reviewer)
        d, _ = _runner_state(tmp_path, project,
                             review={"every": 1, "allow_achieved": False, "stall_rounds": None},
                             autonomy={"until_achieved": True})
        _status(project, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0})
        decision = goal.sync_runner(d, cost_usd=0.0)
        assert decision["action"] == "continue"
        assert "continuing autonomously" in decision.get("detail", "")
        state = goal.status(d)
        assert state["active"] is True and state["last_review"] == "needs_human"
        assert state["advice"]["round"] == 1 and state["advice"]["text"] == "need an API key"
        assert state["review_history"][-1]["applied"] == "continue"
        control = _control(project)
        assert control["advice"] == ["[round 1] need an API key"]
        assert control["pause"] is False and control["stop"] is False
    finally:
        reviewer.close()

    stalled_project = _project(tmp_path, "auto-stalled")
    reviewer2 = FakeChat([
        {"content": '{"verdict":"stalled","reason":"no movement","advice":"change approach"}'},
    ])
    try:
        _save_reviewer(reviewer2)
        d2, _ = _runner_state(tmp_path, stalled_project, budget={"on_no_progress": "pause"},
                              review={"every": 1, "allow_achieved": False, "stall_rounds": None},
                              autonomy={"until_achieved": True})
        _status(stalled_project, rounds={"attempts_started": 1, "attempts_completed": 1,
                                         "attempts_failed": 0})
        decision = goal.sync_runner(d2, cost_usd=0.0)
        assert decision["action"] == "continue"
        assert "stall" in decision.get("detail", "").lower()
        state = goal.status(d2)
        assert state["active"] is True and state["last_review"] == "stalled"
        assert state["advice"]["round"] == 1 and state["advice"]["text"] == "change approach"
        assert state["review_history"][-1]["applied"] == "continue"
        control = _control(stalled_project)
        assert control["advice"] == ["[round 1] change approach"]
        assert control["pause"] is False and control["stop"] is False
    finally:
        reviewer2.close()

    pause_project = _project(tmp_path, "auto-pause")
    reviewer3 = FakeChat([{"content": '{"verdict":"needs_human","reason":"need approval","advice":""}'}])
    try:
        _save_reviewer(reviewer3)
        d3, _ = _runner_state(tmp_path, pause_project,
                              review={"every": 1, "allow_achieved": False, "stall_rounds": None},
                              autonomy={"until_achieved": True, "needs_human_pauses": True})
        _status(pause_project,
                rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0})
        decision = goal.sync_runner(d3, cost_usd=0.0)
        assert decision["action"] == "paused"
        state = goal.status(d3)
        assert state["active"] is False and state["paused_reason"] == "needs_human: need approval"
        control = _control(pause_project)
        assert control["pause"] is True
    finally:
        reviewer3.close()


@pytest.mark.parametrize("policy", ["pause", "stop"])
def test_sync_runner_until_achieved_no_progress_continues(tmp_path, policy):
    project = _project(tmp_path, name=f"auto-np-{policy}")
    d, _ = _runner_state(tmp_path, project,
                         budget={"max_no_progress_rounds": 2, "on_no_progress": policy},
                         autonomy={"until_achieved": True})
    _status(project, no_progress_rounds=2)
    decision = goal.sync_runner(d, cost_usd=0.0)
    assert decision["action"] == "continue"
    assert "No progress" in decision.get("detail", "")
    state = goal.status(d)
    assert state["active"] is True and state["paused_reason"] is None
    assert state["stopped_reason"] is None
    control = _control(project)
    assert control["pause"] is False and control["stop"] is False


def test_sync_runner_until_achieved_keeps_hard_budgets_when_not_ignored(tmp_path):
    project = _project(tmp_path, "auto-cost")
    d, _ = _runner_state(tmp_path, project, budget={"max_cost_usd": 1.0},
                         autonomy={"until_achieved": True, "ignore_budgets": False})
    _status(project, spend={"delegates_usd": 0.7, "orchestrator_usd": 0.2, "reserved_usd": 0.2,
                            "unknown_cost": False})
    assert goal.sync_runner(d, cost_usd=0.0)["action"] == "stopped"
    assert goal.status(d)["stopped_reason"] == "max_cost_usd"
    control = _control(project)
    assert control["stop"] is True and control["reason"] == "max_cost_usd"

    project2 = _project(tmp_path, "auto-deadline")
    d2, _ = _runner_state(tmp_path, project2, budget={"deadline": time.time() - 10},
                          autonomy={"until_achieved": True, "ignore_budgets": False})
    _status(project2)
    assert goal.sync_runner(d2, cost_usd=0.0)["action"] == "stopped"
    assert goal.status(d2)["stopped_reason"] == "deadline"
    control2 = _control(project2)
    assert control2["stop"] is True and control2["reason"] == "deadline"


def test_sync_runner_ignore_budgets_skips_spec_budgets_and_unknown_cost(tmp_path):
    # until_achieved defaults ignore_budgets to true.
    project = _project(tmp_path, "auto-ignore")
    d, _ = _runner_state(tmp_path, project,
                         budget={"max_rounds": 1, "max_cost_usd": 1.0,
                                 "deadline": time.time() - 10, "max_wall_clock_s": 1},
                         autonomy={"until_achieved": True})
    state = goal.read(d)
    state["created"] = time.time() - 100
    goal.write(d, state)
    _status(project, rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
            spend={"delegates_usd": 0.7, "orchestrator_usd": 0.2, "reserved_usd": 0.2,
                   "unknown_cost": False})
    assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
    _status(project, rounds={"attempts_started": 2, "attempts_completed": 2, "attempts_failed": 0},
            spend={"delegates_usd": 0.0, "orchestrator_usd": 0.0, "reserved_usd": 1.0,
                   "unknown_cost": True})
    assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
    state = goal.status(d)
    assert state["active"] is True and state["stopped_reason"] is None
    control = _control(project)
    assert control["pause"] is False and control["stop"] is False

    # Explicit ignore_budgets true with until_achieved false also ignores spec budgets, while the
    # no-progress policy and explicit user stop remain in force.
    project2 = _project(tmp_path, "explicit-ignore")
    d2, _ = _runner_state(tmp_path, project2,
                          budget={"max_cost_usd": 1.0, "max_rounds": 1,
                                  "max_no_progress_rounds": 2, "on_no_progress": "stop"},
                          autonomy={"until_achieved": False, "ignore_budgets": True})
    _status(project2, rounds={"attempts_started": 2, "attempts_completed": 2,
                              "attempts_failed": 0},
            spend={"delegates_usd": 5.0, "orchestrator_usd": 0.0, "reserved_usd": 0.0,
                   "unknown_cost": False})
    assert goal.sync_runner(d2, cost_usd=0.0)["action"] == "continue"
    _status(project2, no_progress_rounds=2)
    assert goal.sync_runner(d2, cost_usd=0.0)["action"] == "stopped"
    assert goal.status(d2)["stopped_reason"] == "no_progress"

    project3 = _project(tmp_path, "user-stop")
    d3, _ = _runner_state(tmp_path, project3, budget={"max_cost_usd": 1.0},
                          autonomy={"until_achieved": True})
    control = _control(project3)
    control.update({"stop": True, "reason": "off"})
    (project3 / "research" / "control.json").write_text(json.dumps(control), encoding="utf-8")
    _status(project3, status="stopped", message="off")
    assert goal.sync_runner(d3, cost_usd=0.0)["action"] == "stopped"
    assert goal.status(d3)["stopped_reason"] == "off"


def test_ignore_budgets_hides_spec_limits_from_runner_initial_continuation_and_review(tmp_path):
    budget = {"max_rounds": 1, "max_cost_usd": 2.0, "max_wall_clock_s": 30,
              "deadline": time.time() - 5}
    project = _project(tmp_path, "runner-ignored-text")
    d, ignored_state = _runner_state(tmp_path, project, budget=budget,
                                     autonomy={"until_achieved": True})
    ignored_state["stops"] = 1
    initial = goal.initial_message(ignored_state["text"], ignored_state)
    assert "Budget: ignored by autonomy; continue until the goal is achieved." in initial
    for stale in ("1 rounds", "0 rounds", "$2.00", "30s"):
        assert stale not in initial
    ignored_state["advice"] = {"round": 1, "text": "Keep going."}
    cont = goal.continuation(ignored_state)
    assert cont == "Target: not set\nReviewer advice: Keep going.\nkeep going, don't give up."
    for stale in ("Budget", "remaining", "0 of 1 rounds left", "cost limit", "$2.00"):
        assert stale not in cont
    evidence = goal._runner_review_input(d, ignored_state, {})
    assert "Budget left: ignored by autonomy (user controls externally)" in evidence
    for stale in ("0 of 1 rounds left", "rounds left", "cost left", "$2.00"):
        assert stale not in evidence

    project2 = _project(tmp_path, "runner-honored-text")
    d2, honored_state = _runner_state(tmp_path, project2, budget=budget,
                                      autonomy={"until_achieved": True, "ignore_budgets": False})
    honored_state["stops"] = 1
    initial = goal.initial_message(honored_state["text"], honored_state)
    assert "Budget: 1 rounds, $2.00, 30s, by " in initial
    honored_state["advice"] = {"round": 1, "text": "Keep going."}
    cont = goal.continuation(honored_state)
    assert cont == "Target: not set\nReviewer advice: Keep going.\nkeep going, don't give up."
    evidence = goal._runner_review_input(d2, honored_state, {})
    assert "Budget left: 1 rounds, $2.00, 30s, by " in evidence
    assert "0 rounds left" in evidence and "$2.00 cost left" in evidence
