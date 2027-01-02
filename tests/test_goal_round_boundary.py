"""Goal mode ends a round after a bounded number of tool calls or seconds so the goal loop can evaluate it."""
from __future__ import annotations

import io
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from fakes import FakeResponses, call, load_runtime, make_session, meta, say, transcript
from repl_driver import wait_until
from freehand import goal, session, workbench


def _journal(h: Path) -> list[dict]:
    lines = (h / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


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


def _write_spec(project: Path, spec: dict, name: str = "goal-spec.json") -> Path:
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def _interactive(d: Path, cwd: Path):
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

    return ui.Interactive(d, cwd, pt_output=DummyOutput(),
                          console=Console(file=io.StringIO(), width=120))


def test_goal_round_ends_at_the_tool_call_boundary(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="true")],
        [call("bash", 2, command="true")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=2)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("go", interactive=False, goal_round=True) == ("replied", "")
        m = meta(h)
        assert m["tool_calls"] == 2 and len(srv.requests) == 2
        boundary = [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
        assert boundary and boundary[-1]["reason"] == "tool_calls" and boundary[-1]["tool_calls"] == 2
        assert boundary[-1]["limit"] == 2 and boundary[-1]["overrun"] == 0
        # The next round resumes the same session normally.
        assert agent.submit("continue", interactive=False, goal_round=True) == ("replied", "finished")
        assert len(srv.requests) == 3
    finally:
        srv.close()


def test_goal_round_ends_at_the_time_boundary(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="sleep 0.2")],
        [call("bash", 2, command="true")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=None, goal_round_seconds=0.05)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("go", interactive=False, goal_round=True) == ("replied", "")
        assert meta(h)["tool_calls"] == 1 and len(srv.requests) == 1
        boundary = [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
        assert boundary and boundary[-1]["reason"] == "seconds"
        assert boundary[-1]["limit"] == 0.05 and boundary[-1]["overrun"] >= 0
    finally:
        srv.close()


def test_bash_timeout_is_capped_at_the_goal_round_deadline(tmp_path):
    """One blocking bash call must not stretch a goal round past its seconds limit (a round overran by 536s)."""
    srv = FakeResponses([
        [call("bash", 1, command="sleep 20", timeout_s=60)],
        [call("bash", 2, command="true")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=None, goal_round_seconds=2)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        t0 = time.monotonic()
        assert agent.submit("go", interactive=False, goal_round=True) == ("replied", "")
        assert time.monotonic() - t0 < 15
        assert meta(h)["tool_calls"] == 1 and len(srv.requests) == 1
        outs = [i["output"] for i in transcript(h) if i.get("type") == "function_call_output"]
        assert "timeout_s 60 capped to" in outs[0] and "goal round ends in" in outs[0]
        assert "[killed after" in outs[0]
        boundary = [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
        assert boundary and boundary[-1]["reason"] == "seconds" and boundary[-1]["overrun"] < 2
    finally:
        srv.close()


def test_bash_timeout_is_not_capped_outside_a_goal_round(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="sleep 3", timeout_s=1)], [say("ok")]])
    try:
        h = make_session(tmp_path, srv.url, goal_round_seconds=2)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("go", interactive=False) == ("replied", "ok")
        outs = [i["output"] for i in transcript(h) if i.get("type") == "function_call_output"]
        assert "[killed after 1s timeout]" in outs[0] and "capped" not in outs[0]
    finally:
        srv.close()


def test_bash_timeout_reports_the_child_processes_it_ended(tmp_path):
    """`nohup job & wait` in one call loses the job at the timeout; the result has to say so."""
    srv = FakeResponses([[call("bash", 1, command="sleep 30 & sleep 30", timeout_s=1)], [say("ok")]])
    try:
        h = make_session(tmp_path, srv.url)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("go", interactive=False) == ("replied", "ok")
        outs = [i["output"] for i in transcript(h) if i.get("type") == "function_call_output"]
        assert "child process(es) this call started" in outs[0]
    finally:
        srv.close()


def test_round_boundary_requires_the_goal_loop_opt_in(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="true")],
        [call("bash", 2, command="true")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=1, goal_round_seconds=0.0001)
        (h / "prompt.md").write_text("Goal mode: follow the current goal.\n", encoding="utf-8")
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        # A goal prompt alone (runner workers, paused goals, a direct resume) does not force a boundary.
        assert agent.submit("go", interactive=False) == ("replied", "finished")
        assert meta(h)["tool_calls"] == 2 and len(srv.requests) == 3
        assert not [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
    finally:
        srv.close()


def test_goal_round_boundary_waits_for_background_jobs(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="echo begun; sleep 0.6; echo finished")],
        [say("Answer while running.")],
        [call("bash", 2, command="true"), say("Now done")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=1, goal_round_seconds=None,
                         mid_tool_steering=True)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()

        def steer() -> None:
            time.sleep(0.15)
            agent.queue_message("what is the plan?")

        threading.Thread(target=steer, daemon=True).start()
        assert agent.submit("go", interactive=True, goal_round=True) == ("replied", "Now done")
        boundary = [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
        assert boundary and boundary[-1]["tool_calls"] == 2
        # The background job finished and its result was delivered before the boundary ended the round.
        assert len(srv.requests) == 3
        assert "background job 1 finished" in json.dumps(srv.requests[2]["input"])
    finally:
        srv.close()


def test_parallel_tool_calls_all_finish_before_the_boundary(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="echo one"), call("bash", 2, command="echo two")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=1)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("go", interactive=False, goal_round=True) == ("replied", "")
        assert meta(h)["tool_calls"] == 2 and len(srv.requests) == 1
        assert agent.submit("continue", interactive=False, goal_round=True) == ("replied", "finished")
        outputs = [i for i in srv.requests[1]["input"] if i.get("type") == "function_call_output"]
        assert [o["call_id"] for o in outputs] == ["call_bash_1", "call_bash_2"]
    finally:
        srv.close()


def test_max_turns_still_stops_before_a_coincident_boundary(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="true")],
        [say("should not be requested")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=1, max_turns=1)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("go", interactive=False, goal_round=True) == ("stopped_max_turns",
                                                                           "max_turns=1 reached")
        assert len(srv.requests) == 1
        assert not [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
    finally:
        srv.close()


def test_goal_round_boundary_active_excludes_paused_and_runner(isolated_home, tmp_path):
    d = tmp_path / "session"
    assert goal.round_boundary_active(d) is False
    goal.write(d, {"active": True, "version": 2, "mode": "auto", "text": "x"})
    assert goal.round_boundary_active(d) is True
    goal.write(d, {"active": False, "version": 2, "text": "x"})
    assert goal.round_boundary_active(d) is False
    goal.write(d, {"active": True, "version": 2, "mode": "runner", "text": "x"})
    assert goal.round_boundary_active(d) is False
    goal.write(d, {"active": True, "version": 2, "text": "x"})
    assert goal.round_boundary_active(d) is True
    goal.write(d, {"active": True, "text": "legacy goal"})
    assert goal.round_boundary_active(d) is True


def test_goal_round_defaults_and_validation(isolated_home, tmp_path):
    mod = load_runtime(tmp_path / "s")
    assert mod.DEFAULT_CONFIG["goal_round_tool_calls"] == 300
    assert mod.DEFAULT_CONFIG["goal_round_seconds"] == 1800

    for bad in ({"goal_round_tool_calls": -1}, {"goal_round_tool_calls": 1.5}, {"goal_round_tool_calls": True},
                {"goal_round_seconds": -1}, {"goal_round_seconds": True}):
        session.settings_path().write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(session.SettingsError):
            session.read_settings()
        with pytest.raises(workbench.WorkbenchError):
            workbench.validate_advanced(bad)
    session.settings_path().write_text('{"goal_round_seconds": Infinity}', encoding="utf-8")
    with pytest.raises(session.SettingsError):
        session.read_settings()
    session.settings_path().write_text('{"goal_round_tool_calls": 0, "goal_round_seconds": 0}', encoding="utf-8")
    assert session.read_settings()["goal_round_tool_calls"] == 0


def test_goal_round_none_uses_defaults_instead_of_disabling(tmp_path, monkeypatch):
    srv = FakeResponses([
        [call("bash", 1, command="true")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=None, goal_round_seconds=None)
        mod = load_runtime(h)
        monkeypatch.setitem(mod.DEFAULT_CONFIG, "goal_round_tool_calls", 1)
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("go", interactive=False, goal_round=True) == ("replied", "")
        boundary = [e for e in _journal(h) if e["kind"] == "goal_round_boundary"]
        assert boundary and boundary[-1]["reason"] == "tool_calls"
    finally:
        srv.close()


def test_terminal_spec_goal_forces_rounds_while_tool_calls_continue(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    spec = _base_spec(_metric_evaluator(project))
    spec["objective"] = "raise the score to two"
    spec["success"]["target"] = 2.0
    spec["review"] = {"every": None, "allow_achieved": False, "stall_rounds": None}
    spec["budget"] = {"max_rounds": 10}
    (project / "goal").mkdir(parents=True, exist_ok=True)
    _write_spec(project, spec, "goal/spec.json")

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
        assert app.handle("/goal --auto raise the score to two") is None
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


def test_interactive_goal_round_keeps_persistent_deadline_across_boundary(tmp_path, monkeypatch):
    deadline = {"type": "reasoning_deadline", "id": "rd_1", "deadline": "2026-12-08T14:00:00Z",
                "reason": "activated"}
    srv = FakeResponses([
        [deadline, call("bash", 1, command="true")],
        [call("bash", 2, command="true")],
        [say("finished")],
    ])
    try:
        h = make_session(tmp_path, srv.url, model="gpt-6.3-astra", reasoning_effort="persistent",
                         auth="api_key", goal_round_tool_calls=1)
        mod = load_runtime(h)
        monkeypatch.setattr(mod._providers.Responses, "api_base", srv.url)
        monkeypatch.setattr(mod.Agent, "credentials", lambda self, force_refresh=False: (None, "api_key"))
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("go", interactive=True, goal_round=True) == ("replied", "")
        # The second response carries no new deadline item; the previous one stays in force for this round.
        assert agent.submit("continue", interactive=True, goal_round=True) == ("replied", "")
        assert agent.submit("finish", interactive=True, goal_round=True) == ("replied", "finished")
    finally:
        srv.close()


def test_background_bash_returns_at_once_and_reports_in_a_later_round(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="echo begun; sleep 1; echo finished", background=True, timeout_s=30)],
        [say("Next round.")],
        [say("Third round.")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=1, goal_round_seconds=None)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        started = time.monotonic()
        assert agent.submit("go", interactive=False, goal_round=True) == ("replied", "")
        assert time.monotonic() - started < 0.6            # the call did not wait for the 1 s job
        output = [i["output"] for i in agent.items if i.get("type") == "function_call_output"][-1]
        assert "started background job 1" in output and "do not sleep-poll" in output
        assert _journal(h)[-1]["kind"] == "goal_round_boundary"
        wait_until(lambda: not agent._jobs, timeout=5, what="the background job to finish")
        assert agent.submit("continue", interactive=False, goal_round=True) == ("replied", "Next round.")
        assert "background job 1 finished" in json.dumps(srv.requests[1]["input"])
        # The note is delivered once, not again on every later round.
        assert agent.submit("again", interactive=False, goal_round=True) == ("replied", "Third round.")
        assert json.dumps(srv.requests[2]["input"]).count("[harness] background job 1 finished") == 1
    finally:
        srv.close()


def test_goal_round_deadline_ends_the_wait_for_a_background_job(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="sleep 30", background=True, timeout_s=40)],
        [say("Waiting on job 1.")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=100, goal_round_seconds=1)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        started = time.monotonic()
        assert agent.submit("go", interactive=False, goal_round=True) == ("replied", "Waiting on job 1.")
        assert 0.9 <= time.monotonic() - started < 10
        boundary = [e for e in _journal(h) if e["kind"] == "goal_round_boundary"][-1]
        assert boundary["reason"] == "seconds" and boundary["tool_calls"] == 1
        assert len(srv.requests) == 2
        # The job keeps its own timeout and stays alive past the boundary; its result reaches a later round.
        assert agent._jobs and agent._jobs[0]["timeout"] == 40
    finally:
        agent._discard_background()
        srv.close()


def test_bash_rejects_a_non_boolean_background_argument(tmp_path):
    srv = FakeResponses([
        [call("bash", 1, command="touch marker", background="yes")],
        [say("ok")],
    ])
    try:
        h = make_session(tmp_path, srv.url, goal_round_tool_calls=10)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        assert agent.submit("go", interactive=False, goal_round=True) == ("replied", "ok")
        output = [i["output"] for i in srv.requests[1]["input"] if i.get("type") == "function_call_output"][-1]
        assert "background must be true or false" in output
        assert not (tmp_path / "work" / "marker").exists()
    finally:
        srv.close()
