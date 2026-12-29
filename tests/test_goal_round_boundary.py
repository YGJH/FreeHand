"""Goal mode ends a turn after a bounded number of tool calls or seconds so the goal loop can evaluate the round."""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

from fakes import FakeResponses, call, load_runtime, make_session, meta, say
from repl_driver import wait_until
from freehand import goal, session


def _journal(h: Path) -> list[dict]:
    lines = (h / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _goal_prompt(h: Path) -> None:
    (h / "prompt.md").write_text("Goal mode: follow the current goal.\n", encoding="utf-8")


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


def test_goal_mode_ends_the_turn_at_the_tool_call_boundary(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="true")],
        [call("bash", 2, command="true")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=2)
        _goal_prompt(h)
        mod = load_runtime(h)
        assert mod.Agent(h).run() == 0
        m = meta(h)
        assert m["status"] == "done" and m["tool_calls"] == 2 and len(srv.requests) == 2
        boundary = [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
        assert boundary and boundary[-1]["reason"] == "tool_calls" and boundary[-1]["tool_calls"] == 2
        # The next round resumes the same session normally.
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("continue") == ("replied", "finished")
        assert len(srv.requests) == 3
    finally:
        srv.close()


def test_goal_mode_ends_the_turn_at_the_time_boundary(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="sleep 0.2")],
        [call("bash", 2, command="true")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=None, goal_round_seconds=0.05)
        _goal_prompt(h)
        assert load_runtime(h).Agent(h).run() == 0
        m = meta(h)
        assert m["status"] == "done" and m["tool_calls"] == 1 and len(srv.requests) == 1
        boundary = [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
        assert boundary and boundary[-1]["reason"] == "seconds"
    finally:
        srv.close()


def test_round_boundary_only_applies_to_goal_mode(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="true")],
        [call("bash", 2, command="true")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=1, goal_round_seconds=0.0001)
        assert load_runtime(h).Agent(h).run() == 0
        m = meta(h)
        assert m["status"] == "done" and m["tool_calls"] == 2 and len(srv.requests) == 3
        assert not [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
    finally:
        srv.close()


def test_goal_mode_applies_default_round_boundary(tmp_path):
    mod = load_runtime(tmp_path / "s")
    assert mod.DEFAULT_CONFIG["goal_round_tool_calls"] == 100
    assert mod.DEFAULT_CONFIG["goal_round_seconds"] == 1800


def test_terminal_spec_goal_forces_rounds_while_tool_calls_continue(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    spec = _base_spec(_metric_evaluator(project))
    spec["objective"] = "raise the score to two"
    spec["success"]["target"] = 2.0
    spec["review"] = {"every": None, "allow_achieved": False, "stall_rounds": None}
    _write_spec(project, spec)

    main = FakeResponses([
        [call("bash", 1, command="true")],
        [call("bash", 2, command="true")],
        [call("bash", 3, command='printf 2.0 > artifact.txt')],
        [call("bash", 4, command="true")],
    ])
    try:
        session.save_setting("api_base", main.url)
        session.save_setting("goal_round_tool_calls", 2)
        d = session.create(project, interactive=True)
        app = _interactive(d, project)
        assert app.handle("/goal --spec goal-spec.json") is None
        wait_until(lambda: (goal.status(d) or {}).get("achieved") is True and not app.busy,
                   what="goal achieved through forced round boundaries")
        state = goal.status(d)
        assert state["stops"] == 2
        assert state["best"]["metric"] == 2.0
        assert len(main.requests) == 4
        ledger = [json.loads(line) for line in
                  (d / ".state" / "goal" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
                  if line.strip()]
        assert len(ledger) == 3
        assert [row["decision"] for row in ledger[1:]] == ["discard", "keep"]
        boundary = [e for e in _journal(d) if e["kind"] == "goal_round_boundary"]
        assert len(boundary) == 2 and all(e["tool_calls"] == 2 for e in boundary)
    finally:
        main.close()
