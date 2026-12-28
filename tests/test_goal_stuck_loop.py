"""Anti-stall steering for /goal continuations, default stall reviews, and legacy repeated-reply warnings."""
from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

import pytest

from fake_providers import FakeChat
from fakes import FakeResponses, say
from repl_driver import wait_until
from freehand import goal, session


def _write_script(project: Path, name: str, body: str) -> str:
    path = project / name
    path.write_text(body, encoding="utf-8")
    return f'"{sys.executable}" "{path}"'


def _metric_evaluator(project: Path) -> str:
    return _write_script(project, "evaluator.py", (
        "import json, os\n"
        "from pathlib import Path\n"
        "value = float(Path(os.environ['GOAL_ARTIFACT']).read_text(encoding='utf-8').strip())\n"
        "print(json.dumps({'score': value}))\n"
    ))


def _base_spec(evaluate: str) -> dict:
    return {
        "version": 2,
        "objective": "raise the score",
        "success": {
            "evaluate": evaluate,
            "metric_key": "score",
            "direction": "max",
            "artifact": "artifact.txt",
            "min_delta": 1e-9,
            "repeats": 1,
            "timeout_s": 10,
            "frozen_files": [],
        },
        "budget": {},
    }


def _write_spec(project: Path, spec: dict) -> Path:
    path = project / "goal-spec.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def _interactive(d: Path, cwd: Path):
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

    return ui.Interactive(d, cwd, pt_output=DummyOutput(),
                          console=Console(file=io.StringIO(), width=120))


def test_continuation_warns_on_no_progress_duplicate_and_rotates_directions(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    spec = _base_spec(_metric_evaluator(project))
    spec["review"] = {"every": None, "allow_achieved": False, "stall_rounds": None}
    spec["directions"] = ["Switch algorithm", "Profile the bottleneck"]
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / "session"
    state = goal.start_spec(session_dir, spec_path, cwd=project)

    state["stops"] = 2
    state["no_progress_rounds"] = 2
    state["last_eval"] = {"decision": "discard", "metric": 1.0, "duplicate_of": "000", "error": None}
    cont = goal.continuation(state)
    assert cont != goal.KEEP_GOING
    assert "No-progress warning: 2 consecutive round(s) did not improve the verified metric." in cont
    assert "Duplicate deliverable: the last artifact is structurally identical to attempt 000." in cont
    assert "Do not repeat your previous reply or the same approach." in cont
    assert "substantively different" in cont
    assert "make a concrete change" in cont and "investigation step" in cont
    assert "Suggested direction: Switch algorithm" in cont

    state["stops"] = 3
    state["last_eval"] = {"decision": "discard", "metric": 1.0, "duplicate_of": None, "error": None}
    cont2 = goal.continuation(state)
    assert "Suggested direction: Profile the bottleneck" in cont2
    assert "Duplicate deliverable" not in cont2
    assert cont2 != cont

    state["stops"] = 4
    cont3 = goal.continuation(state)
    assert "Suggested direction: Switch algorithm" in cont3

    clean = dict(state)
    clean["stops"] = 1
    clean["no_progress_rounds"] = 0
    clean["last_eval"] = {"decision": "keep", "metric": 2.5, "delta": 1.5, "error": None}
    fresh = goal.continuation(clean)
    assert "No-progress warning" not in fresh
    assert "Duplicate deliverable" not in fresh
    assert "Do not repeat your previous reply" not in fresh

    invalid = dict(clean)
    invalid["last_eval"] = {"decision": "invalid", "metric": None, "error": "evaluator failed"}
    assert "No-progress warning:" in goal.continuation(invalid)


def test_terminal_spec_goal_stuck_loop_steers_and_stops_at_max_rounds(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("123519", encoding="utf-8")
    spec = _base_spec(_metric_evaluator(project))
    spec["objective"] = "Improve the kernel benchmark score"
    spec["success"]["target"] = 200000.0
    spec["budget"] = {"max_rounds": 3}
    spec["directions"] = ["Fuse the reduction kernels", "Profile and tune the pollers"]
    spec["autonomy"] = {"until_achieved": True, "ignore_budgets": False}
    _write_spec(project, spec)

    reply_text = "Score 123,519; sweep, pollers, and all five CPU kernels active."
    main = FakeResponses([[say(reply_text)], [say(reply_text)], [say(reply_text)]])
    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "artifact never changes",
        "advice": "Read competition discussions and try a different algorithm."})}])
    try:
        session.save_setting("api_base", main.url)
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        d = session.create(project, interactive=True)
        app = _interactive(d, project)
        assert app.handle("/goal --spec goal-spec.json") is None
        wait_until(lambda: (goal.status(d) or {}).get("stopped_reason") == "max_rounds" and not app.busy,
                   what="spec goal stopped at max rounds")
        state = goal.status(d)
        assert state["active"] is False and state["stopped_reason"] == "max_rounds"
        assert state["stops"] == 3 and state["no_progress_rounds"] == 3
        assert len(main.requests) == 3 and len(reviewer.requests) == 1
        users = [i["content"][0]["text"] for i in json.loads((d / "transcript.json").read_text())["items"]
                 if i.get("role") == "user"]
        continuations = users[1:]
        assert len(continuations) == 2
        for cont in continuations:
            assert cont != goal.KEEP_GOING
            assert "Goal round" in cont
            assert "No-progress warning:" in cont
            assert "Do not repeat your previous reply" in cont
        assert "Suggested direction: Profile and tune the pollers" in continuations[0]
        assert "Suggested direction: Fuse the reduction kernels" in continuations[1]
        assert "Duplicate deliverable: the last artifact is structurally identical to attempt 000." in continuations[0]
        assert "Read competition discussions and try a different algorithm." in continuations[1]

        ledger = [json.loads(line) for line in
                  (d / ".state" / "goal" / "ledger.jsonl").read_text().splitlines() if line.strip()]
        assert ledger[0]["attempt"] == "000" and ledger[0]["metric"] == 123519.0
        attempts = ledger[1:]
        assert len(attempts) == 3
        assert {row["duplicate_of"] for row in attempts} == {"000"}
        assert all(row["decision"] == "discard" for row in attempts)
        assert not any(row["best_improved"] for row in attempts)
        requested = [json.dumps(request) for request in main.requests]
        assert all("No-progress warning:" in body for body in requested[1:])
        assert "Read competition discussions and try a different algorithm." in requested[2]
    finally:
        main.close()
        reviewer.close()


def test_terminal_legacy_goal_warns_when_replies_repeat(isolated_home, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    reply_text = "Score 123,519; sweep, pollers, and all five CPU kernels active."
    main = FakeResponses([[say(reply_text)], [say(reply_text)], [say(reply_text)]])
    reviewer = FakeChat([{"content": "goal achieved."}])
    try:
        session.save_setting("api_base", main.url)
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        d = session.create(work, interactive=True)
        app = _interactive(d, work)
        assert app.handle("/goal terminal task") is None
        wait_until(lambda: (goal.status(d) or {}).get("achieved") is True and not app.busy,
                   what="legacy goal achieved")
        state = goal.status(d)
        assert state["stops"] == 3 and state["reviews"] == 1 and state["repeat_warnings"] == 1
        assert len(main.requests) == 3 and len(reviewer.requests) == 1
        users = [i["content"][0]["text"] for i in json.loads((d / "transcript.json").read_text())["items"]
                 if i.get("role") == "user"]
        assert "terminal task" in users[0]
        assert users[1] == goal.KEEP_GOING
        assert users[2] != goal.KEEP_GOING
        assert "do not repeat" in users[2].lower()
        assert "substantively different approach" in users[2]
    finally:
        main.close()
        reviewer.close()


def test_load_spec_stall_rounds_defaults_and_explicit_values(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    evaluate = _metric_evaluator(project)

    def load(review=None):
        spec = _base_spec(evaluate)
        if review is not None:
            spec["review"] = review
        return goal.load_spec(_write_spec(project, spec), project)

    assert load()["review"] == {"every": 3, "allow_achieved": False, "stall_rounds": 2}
    assert load({})["review"] == {"every": 3, "allow_achieved": False, "stall_rounds": 2}
    disabled = load({"stall_rounds": None})
    assert disabled["review"]["stall_rounds"] is None and disabled["review"]["every"] == 3
    explicit = load({"every": None, "stall_rounds": 3})
    assert explicit["review"] == {"every": None, "allow_achieved": False, "stall_rounds": 3}
    for bad in ("2", 0, -1, True):
        with pytest.raises(goal.GoalError):
            load({"stall_rounds": bad})


def test_runner_default_stall_rounds_triggers_reviewer_once_per_round(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    spec = _base_spec(_metric_evaluator(project))
    spec["runner"] = {"command": "true", "attach_only": True}
    spec_path = _write_spec(project, spec)
    d = session.create(project, interactive=False)
    goal.start_spec(d, spec_path, cwd=project)

    def status(**fields):
        data = {
            "version": 1, "status": "running", "phase": "attempting",
            "heartbeat_at": time.time(),
            "rounds": {"attempts_started": 0, "attempts_completed": 0, "attempts_failed": 0},
            "last_eval": None, "no_progress_rounds": 0,
            "spend": {"delegates_usd": 0.0, "orchestrator_usd": 0.0, "reserved_usd": 0.0,
                      "unknown_cost": False},
            "message": "", "last_error": None,
        }
        data.update(fields)
        path = project / "research" / "status.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "no artifact change", "advice": "Switch algorithms."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        rounds = {"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0}
        status(rounds=rounds, no_progress_rounds=1)
        assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer.requests) == 0
        status(rounds=rounds, no_progress_rounds=2)
        assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer.requests) == 1
        state = goal.status(d)
        assert state["last_review"] == "steer" and state["last_review_round"] == 1
        control = json.loads((project / "research" / "control.json").read_text(encoding="utf-8"))
        assert "[round 1] Switch algorithms." in control["advice"]
        assert goal.sync_runner(d, cost_usd=0.0)["action"] == "continue"
        assert len(reviewer.requests) == 1
    finally:
        reviewer.close()
