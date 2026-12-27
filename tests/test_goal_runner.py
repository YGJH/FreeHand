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
        "pid_file": "research/runner.pid", "log_file": "research/runner.log",
        "poll_s": 10.0, "stale_s": 300.0,
    }
    assert goal.load_spec(_write_spec(project, _base_spec(), "plain.json"), project)["runner"] is None

    for bad in ({}, {"command": ""}, {"command": 3}, {"command": "x", "attach_only": "yes"},
                {"command": "x", "poll_s": 0}, {"command": "x", "poll_s": -1},
                {"command": "x", "stale_s": 0}, {"command": "x", "poll_s": "10"},
                {"command": "x", "poll_s": True}, {"command": "x", "stale_s": float("inf")},
                {"command": "x", "status_file": "/tmp/status.json"},
                {"command": "x", "control_file": "../control.json"},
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
        assert app.handle("/goal --spec runner-spec.json") is None
        assert not app.busy and len(main.requests) == 0
        assert "Goal runner attached." in console.file.getvalue()
        state = goal.status(d)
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
        status, result = client.request(at + "/goal", {"text": "--spec runner-spec.json"})
        assert status == 200 and result["result"] == "started"
        assert "attached" in result["message"]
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
