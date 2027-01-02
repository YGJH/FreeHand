"""Goal mode: automatic continuation, a DeepSeek review every third stop, and the web /goal command."""
from __future__ import annotations

import json
from pathlib import Path

from fake_providers import FakeChat
from fakes import FakeResponses, say
from repl_driver import wait_until
from test_server import Client
from freehand import goal, session


def test_reviewer_parses_only_the_two_allowed_answers(isolated_home, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert goal.verdict("goal achieved.") == "achieved"
    assert goal.verdict("goal achieve.") == "achieved"
    assert goal.verdict("keep going, don't give up.") == "continue"
    assert goal.verdict("I cannot do that.") == "continue"
    assert goal.verdict("") == "continue"
    assert "finish kaggle" in goal.initial_message("finish kaggle")
    assert "finish kaggle" in goal.describe({"text": "finish kaggle", "active": True, "stops": 0, "reviews": 0})
    monkeypatch.setattr(session, "load_settings", lambda: {})
    verdict, detail = goal.review(Path("/tmp/nonexistent-goal-session"), "finish kaggle")
    assert verdict == "unavailable" and "Goal mode is off" in detail


def test_advance_reviews_every_third_stop_and_never_stops_for_a_continue(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": "keep going, don't give up."}, {"content": "goal achieved."}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "deepseek-v4-pro", "auth": "none"})
        session_dir = tmp_path / "goal-session"
        (session_dir / ".state").mkdir(parents=True)
        goal.start(session_dir, "solve the task")
        decisions = [goal.advance(session_dir) for _ in range(3)]
        assert [d["action"] for d in decisions] == ["continue", "continue", "continue"]
        assert len(reviewer.requests) == 1
        state = goal.status(session_dir)
        assert state["stops"] == 3 and state["reviews"] == 1 and state["active"] is True
        # A second review at stop 6 can end the goal; after that nothing continues it.
        for _ in range(3):
            last = goal.advance(session_dir)
        assert last["action"] == "achieved" and last["message"] == goal.ACHIEVED
        assert len(reviewer.requests) == 2
        state = goal.status(session_dir)
        assert state["active"] is False and state["achieved"] is True
        assert goal.advance(session_dir)["action"] == "none"
    finally:
        reviewer.close()


def test_web_goal_command_continues_until_the_reviewer_achieves_it(isolated_home, tmp_path):
    main = FakeResponses([[say("working one")], [say("working two")], [say("working three")],
                         [say("second one")], [say("second two")], [say("second three")]])
    reviewer = FakeChat([{"content": "goal achieved."}, {"content": "goal achieved."}])
    client = Client(tmp_path / "project")
    try:
        session.set_trust(client.hub.cwd, True)
        session.save_setting("api_base", main.url)
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "deepseek-v4-pro", "auth": "none"})
        sid = client.request("/api/sessions", {})[1]["id"]
        at = f"/api/sessions/{sid}"
        events = []
        client.hub.controller(sid).listeners.append(events.append)
        status, result = client.request(at + "/goal", {"text": "solve the task"})
        assert status == 200 and result["result"] == "started"
        wait_until(lambda: client.request(at)[1]["state"]["goal"]["achieved"] is True, what="goal achieved")
        # Before each continued turn the page is told the new round, cost and elapsed time.
        continues = [e for e in events if e.get("type") == "goal" and e.get("status") == "continue"]
        assert [e["state"]["goal"]["rounds"] for e in continues] == [1, 2]
        state = client.request(at)[1]["state"]
        assert state["goal"]["active"] is False and state["goal"]["reviews"] == 1
        assert state["goal"]["rounds"] == 3 and state["goal"]["next_review"] is None
        assert "cost_usd" in state["goal"] and "elapsed_s" in state["goal"]
        assert len(main.requests) == 3 and len(reviewer.requests) == 1
        assert "working three" in json.dumps(client.request(at)[1]["history"])
        # The same command can show status and clear an unfinished goal.
        assert client.request(at + "/goal", {"text": ""})[1]["goal"]["achieved"] is True
        wait_until(lambda: not client.request(at)[1]["state"]["busy"], what="first goal turn ends")
        status, result = client.request(at + "/goal", {"text": "another task"})
        assert status == 200 and result["result"] == "started"
        wait_until(lambda: not client.request(at)[1]["state"]["busy"], what="second goal turn ends")
        assert client.request(at + "/goal", {"text": "off"})[0] == 200
        assert client.request(at + "/goal", {"text": ""})[1]["goal"] is None
    finally:
        main.close()
        reviewer.close()
        client.close()


def test_terminal_goal_command_auto_continues_and_marks_achieved(isolated_home, tmp_path):
    import io
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

    main = FakeResponses([[say("one")], [say("two")], [say("three")]])
    reviewer = FakeChat([{"content": "goal achieved."}])
    try:
        session.save_setting("api_base", main.url)
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "deepseek-v4-pro", "auth": "none"})
        d = session.create(tmp_path, interactive=True)
        app = ui.Interactive(d, tmp_path, pt_output=DummyOutput(),
                             console=Console(file=io.StringIO(), width=120))
        assert app.handle("/goal terminal task") is None
        wait_until(lambda: (goal.status(d) or {}).get("achieved") is True, what="terminal goal achieved")
        assert len(main.requests) == 3 and len(reviewer.requests) == 1
        users = [i["content"][0]["text"] for i in json.loads((d / "transcript.json").read_text())["items"]
                 if i.get("role") == "user"]
        assert "terminal task" in users[0] and users[1:] == [goal.KEEP_GOING, goal.KEEP_GOING]
    finally:
        main.close()
        reviewer.close()


def test_goal_present_shows_rounds_next_review_cost_and_elapsed():
    state = {"text": "solve", "active": True, "stops": 2, "reviews": 0, "created": 100.0, "cost_start": 1.0}
    shown = goal.present(state, cost_usd=2.5, now=160.0)
    assert shown["rounds"] == 2 and shown["next_review"] == 1
    assert shown["cost_usd"] == 1.5 and shown["elapsed_s"] == 60.0
    text = goal.describe(shown)
    assert "round 2" in text and "next review in 1" in text and "$1.50" in text and "1m 0s" in text
    assert goal.present({**state, "achieved": True}, cost_usd=2.5, now=160.0)["next_review"] is None


def test_score_history_lists_rounds_and_serves_the_goal_chart(isolated_home, tmp_path):
    client = Client(tmp_path / "project")
    try:
        session.set_trust(client.hub.cwd, True)
        sid = client.request("/api/sessions", {})[1]["id"]
        d = client.hub.controller(sid).dir
        goal.write(d, {
            "version": 2, "text": "minimize the score", "active": True, "stops": 3, "created": 100.0,
            "spec": {"success": {"metric_key": "score", "direction": "min", "target": 4}},
            "best": {"metric": 4.0, "round": 3}, "last_eval": {"metric": 4.0, "round": 3},
        })
        rows = [
            {"attempt": "000", "round": 0, "valid": True, "metric": 10.0, "decision": "baseline",
             "best_improved": True, "at": 101.0},
            {"attempt": "001", "round": 1, "valid": True, "metric": 7.5, "decision": "keep",
             "best_improved": True, "delta": -2.5, "at": 102.0},
            {"attempt": "002", "round": 2, "valid": False, "metric": None, "decision": "invalid", "at": 103.0},
            {"attempt": "003", "round": 3, "valid": True, "metric": 4.0, "decision": "keep",
             "best_improved": True, "delta": -3.5, "at": 104.0},
        ]
        ledger = d / ".state" / "goal" / "ledger.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        history = goal.score_history(d)
        assert history["metric_key"] == "score" and history["direction"] == "min"
        assert history["target"] == 4.0 and history["best_metric"] == 4.0 and history["best_round"] == 3
        assert [(p["round"], p["metric"], p["valid"]) for p in history["points"]] == [
            (0, 10.0, True), (1, 7.5, True), (2, None, False), (3, 4.0, True)]
        status, served = client.request(f"/api/sessions/{sid}/goal-history")
        assert status == 200 and served == history
    finally:
        client.close()


def test_cost_reminder_is_soft_and_fires_once(isolated_home, tmp_path):
    session_dir = tmp_path / "goal-session"
    (session_dir / ".state").mkdir(parents=True)
    goal.start(session_dir, "solve", cost_usd=1.0)
    session.save_setting("goal_cost_reminder_usd", 2.0)
    assert goal.cost_reminder(session_dir, 2.5) is None
    reminder = goal.cost_reminder(session_dir, 3.0)
    assert reminder and "$2.00 spent" in reminder and "/goal off" in reminder
    assert goal.status(session_dir)["active"] is True
    assert goal.cost_reminder(session_dir, 3.5) is None


def test_reviewer_receives_read_only_workspace_evidence(isolated_home, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "result.txt").write_text("score 0.91", encoding="utf-8")
    d = session.create(work, interactive=True)
    outputs = d / "log" / "outputs"
    outputs.mkdir(parents=True)
    outfile = outputs / "t001_c1.txt"
    outfile.write_text("$ pytest -q\nFAILED test_x.py::test_score\n1 failed\n", encoding="utf-8")
    journal = d / "log" / "journal.jsonl"
    journal.write_text(
        json.dumps({"ts": 1, "turn": 1, "kind": "tool_call", "tool": "bash",
                    "args": json.dumps({"command": "pytest -q"})}) + "\n" +
        json.dumps({"ts": 2, "turn": 1, "kind": "tool_result", "tool": "bash", "exit_code": 1,
                    "killed": False, "duration_s": 0.5, "chars": 40, "output": str(outfile)}) + "\n",
        encoding="utf-8")
    evidence = goal.workspace_evidence(d)
    assert "result.txt" in evidence and "pytest -q" in evidence
    assert "exit 1" in evidence and "FAILED test_x.py::test_score" in evidence
    reviewer = FakeChat([{"content": "keep going, don't give up."}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        answer, _ = goal.review(d, "raise the score")
        assert answer == "continue"
        sent = json.dumps(reviewer.requests[0])
        assert "result.txt" in sent and "FAILED test_x.py::test_score" in sent and "exit 1" in sent
    finally:
        reviewer.close()


def test_goal_reviewer_is_chosen_in_settings_and_goal_is_disabled_when_unset(isolated_home, tmp_path):
    import io
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

    # Terminal /goal refuses before any model call when no reviewer is configured.
    d = session.create(tmp_path / "terminal", interactive=True)
    app = ui.Interactive(d, tmp_path / "terminal", pt_output=DummyOutput(),
                         console=Console(file=io.StringIO(), width=120))
    assert app.handle("/goal terminal task") is None
    assert goal.status(d) is None
    assert "Goal mode is off" in app.c.file.getvalue()

    client = Client(tmp_path / "project")
    try:
        session.write_settings({
            "connections": {"rev": {"name": "Reviewer", "config": {
                "provider": "openai-chat", "api_base": "http://127.0.0.1:9/v1", "model": "judge",
                "auth": "none"}}},
            "provider": "openai-chat", "api_base": "http://127.0.0.1:9/v1", "model": "judge", "auth": "none",
            "active_connection": "rev",
        })
        session.set_trust(client.hub.cwd, True)
        shown = client.request("/api/settings")[1]
        assert any(c["id"] == "rev" and c["name"] == "Reviewer" and c["model"] == "judge"
                   for c in shown["connection_options"])
        sid = client.request("/api/sessions", {})[1]["id"]
        status, error = client.request(f"/api/sessions/{sid}/goal", {"text": "solve"})
        assert status == 409 and "Goal mode is off" in error["error"]
        status, shown = client.request("/api/settings", {"key": "goal_reviewer",
            "value": {"connection": "rev", "model": "judge-2"}})
        assert status == 200 and shown["goal_reviewer"] == {"connection": "rev", "model": "judge-2"}
        cfg, problem = goal.reviewer_config()
        assert problem is None and cfg["model"] == "judge-2" and cfg["provider"] == "openai-chat"
        assert client.request("/api/settings", {"key": "goal_reviewer",
            "value": {"connection": "missing"}})[0] == 400
        assert client.request("/api/settings", {"key": "goal_reviewer", "value": None})[0] == 200
        assert client.request("/api/settings")[1]["goal_reviewer"] is None
        status, shown = client.request("/api/settings", {"key": "goal_cost_reminder_usd", "value": 5})
        assert status == 200 and shown["goal_cost_reminder_usd"] == 5.0
        assert client.request("/api/settings", {"key": "goal_cost_reminder_usd", "value": -1})[0] == 400
        assert client.request("/api/settings", {"key": "goal_cost_reminder_usd", "value": True})[0] == 400
        assert client.request("/api/settings", {"key": "goal_cost_reminder_usd", "value": None})[0] == 200
        assert client.request("/api/settings")[1]["goal_cost_reminder_usd"] is None
        status, shown = client.request("/api/settings", {"key": "goal_review_every", "value": 2})
        assert status == 200 and shown["goal_review_every"] == 2
        for bad in (0, -1, 1.5, True, "2"):
            assert client.request("/api/settings", {"key": "goal_review_every", "value": bad})[0] == 400
        assert client.request("/api/settings", {"key": "goal_review_every", "value": None})[0] == 200
        assert client.request("/api/settings")[1]["goal_review_every"] is None
    finally:
        client.close()


def test_legacy_reviewer_returns_structured_advice_and_records_history(isolated_home, tmp_path):
    reviewer = FakeChat([
        {"content": json.dumps({"verdict": "continue", "reason": "still working",
                                "advice": "Try a different decomposition."})},
    ], usage={"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.02})
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session.save_setting("goal_review_every", 2)
        session_dir = tmp_path / "legacy-structured"
        (session_dir / ".state").mkdir(parents=True)
        goal.start(session_dir, "solve the task")
        first = goal.advance(session_dir)
        assert first["action"] == "continue" and "Reviewer advice" not in first["message"]
        second = goal.advance(session_dir)
        assert second["action"] == "continue"
        assert "Reviewer advice: Try a different decomposition." in second["message"]
        state = goal.status(session_dir)
        assert state["advice"]["text"] == "Try a different decomposition."
        assert state["review_history"][-1]["verdict"] == "continue"
        assert state["review_history"][-1]["trigger"] == "periodic"
        assert state["review_audit"][-1]["round"] == 2
        assert state["reviewer_cost_usd"] == 0.02
        third = goal.advance(session_dir)
        assert third["action"] == "continue"
        assert "Reviewer advice" not in third["message"]
        assert "Reviewer guidance from round 2 (advisory): Try a different decomposition." in third["message"]
    finally:
        reviewer.close()


def test_legacy_goal_honours_budget_and_shows_advice_in_present(isolated_home, tmp_path):
    session_dir = tmp_path / "legacy-budget"
    (session_dir / ".state").mkdir(parents=True)
    goal.start(session_dir, "solve", budget={"max_rounds": 1, "max_wall_clock_s": 3600})
    state = goal.status(session_dir)
    assert state["budget"] == {"max_rounds": 1, "max_wall_clock_s": 3600}
    decision = goal.advance(session_dir)
    assert decision["action"] == "stopped" and "max rounds" in decision["message"]
    state = goal.status(session_dir)
    assert state["active"] is False and state["stopped_reason"] == "max_rounds"
    shown = goal.present({**state, "advice": {"round": 2, "text": "Focus on the bottleneck."}},
                         cost_usd=0.0, now=10.0)
    assert shown["advice"]["text"] == "Focus on the bottleneck."
    text = goal.describe(shown)
    assert "Advice (round 2): Focus on the bottleneck." in text
    assert "review every" in text


def test_goal_review_every_setting_controls_legacy_cadence_and_next_review(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": "keep going, don't give up."},
                         {"content": "keep going, don't give up."}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "deepseek-v4-pro", "auth": "none"})
        session.save_setting("goal_review_every", 2)
        session_dir = tmp_path / "goal-session"
        (session_dir / ".state").mkdir(parents=True)
        goal.start(session_dir, "solve the task")
        assert goal.advance(session_dir)["action"] == "continue"
        assert len(reviewer.requests) == 0
        assert goal.present(goal.status(session_dir))["next_review"] == 1
        assert goal.advance(session_dir)["action"] == "continue"
        assert len(reviewer.requests) == 1
        state = goal.status(session_dir)
        assert state["stops"] == 2 and state["reviews"] == 1
        assert goal.present(state)["next_review"] == 2
    finally:
        reviewer.close()


def test_goal_review_every_setting_overrides_spec_review_every(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": '{"verdict":"continue","reason":"ok","advice":""}'}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session.save_setting("goal_review_every", 2)
        session_dir, _, _, _ = _start(tmp_path, name="cadence", changes={
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None}})
        assert goal.advance(session_dir)["action"] == "continue"
        assert len(reviewer.requests) == 0 and goal.status(session_dir)["reviews"] == 0
        assert goal.advance(session_dir)["action"] == "continue"
        assert len(reviewer.requests) == 1
        state = goal.status(session_dir)
        assert state["stops"] == 2 and state["reviews"] == 1 and state["last_review_round"] == 2
        assert goal.present(state)["next_review"] == 2
    finally:
        reviewer.close()


# ---- spec-driven goal loops ------------------------------------------------------------------------------------

import hashlib
import sys
import time

import pytest


def _write_script(project: Path, name: str, body: str) -> str:
    path = project / name
    path.write_text(body, encoding="utf-8")
    return f'"{sys.executable}" "{path}"'


def _metric_evaluator(project: Path, key: str = "score", name: str = "evaluator.py") -> str:
    return _write_script(project, name, (
        "import json, os\n"
        "from pathlib import Path\n"
        "path = Path(os.environ['GOAL_ARTIFACT'])\n"
        "text = path.read_text(encoding='utf-8').strip()\n"
        "value = float(text)\n"
        f"print(json.dumps({{{key!r}: value}}))\n"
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
        "review": {"every": 3, "allow_achieved": False, "stall_rounds": None},
    }


def _merge(base: dict, changes: dict) -> dict:
    out = json.loads(json.dumps(base))
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key].update(value)
        else:
            out[key] = value
    return out


def _write_spec(project: Path, spec: dict, name: str = "goal-spec.json") -> Path:
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def _write_auto_spec(project: Path, spec: dict) -> Path:
    return _write_spec(project, spec, "goal/spec.json")


def _start(tmp_path: Path, *, artifact: str = "1.0", changes: dict | None = None,
           name: str = "project", cost_usd: float = 0.0) -> tuple[Path, Path, dict, Path]:
    project = tmp_path / name
    project.mkdir(parents=True, exist_ok=True)
    (project / "artifact.txt").write_text(artifact, encoding="utf-8")
    evaluate = _metric_evaluator(project)
    spec = _merge(_base_spec(evaluate), changes or {})
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / (name + "-session")
    (session_dir / ".state").mkdir(parents=True, exist_ok=True)
    state = goal.start_spec(session_dir, spec_path, cwd=project, cost_usd=cost_usd)
    return session_dir, project, state, spec_path


def _set_artifact(project: Path, value: str) -> None:
    (project / "artifact.txt").write_text(value, encoding="utf-8")


def _records(session_dir: Path) -> list[dict]:
    root = session_dir / ".state" / "goal" / "attempts"
    return [json.loads(p.read_text()) for p in sorted(root.glob("*/record.json"))]


def _ledger(session_dir: Path) -> list[dict]:
    path = session_dir / ".state" / "goal" / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_goal_start_refuses_to_overwrite_an_active_or_paused_goal(isolated_home, tmp_path):
    session_dir = tmp_path / "guard-session"
    (session_dir / ".state").mkdir(parents=True)
    goal.start(session_dir, "first goal")
    with pytest.raises(goal.GoalError):
        goal.start(session_dir, "second goal")
    assert goal.status(session_dir)["text"] == "first goal"
    assert goal.parse_command("--replace second goal") == {"action": "text", "text": "second goal",
                                                           "replace": True}
    goal.start(session_dir, "second goal", replace=True)
    assert goal.status(session_dir)["text"] == "second goal"
    goal.pause(session_dir)
    with pytest.raises(goal.GoalError):
        goal.start(session_dir, "third goal")
    goal.start(session_dir, "third goal", replace=True)
    assert goal.status(session_dir)["text"] == "third goal"
    assert goal.pause(session_dir)["active"] is False


def test_goal_start_guard_also_blocks_spec_goals(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    spec_path = _write_spec(project, _merge(_base_spec(_metric_evaluator(project)), {}))
    session_dir = tmp_path / "guard-spec"
    (session_dir / ".state").mkdir(parents=True)
    goal.start(session_dir, "legacy goal")
    with pytest.raises(goal.GoalError):
        goal.start_spec(session_dir, spec_path, cwd=project)
    goal.start_spec(session_dir, spec_path, cwd=project, replace=True)
    assert goal.status(session_dir)["version"] == 2


def test_render_prompt_rejects_a_missing_placeholder(isolated_home):
    with pytest.raises(ValueError):
        goal.render_prompt("legacy_initial")


def test_parse_command_cases_and_errors():
    assert goal.parse_command("") == {"action": "show"}
    assert goal.parse_command("   ") == {"action": "show"}
    for word in ("off", "stop", "clear", "none", " OFF "):
        assert goal.parse_command(word) == {"action": "off"}
    assert goal.parse_command("pause") == {"action": "pause"}
    assert goal.parse_command("resume") == {"action": "resume"}
    assert goal.parse_command("done") == {"action": "done"}
    assert goal.parse_command("achieved") == {"action": "done"}
    assert goal.parse_command("final") == {"action": "final"}
    assert goal.parse_command("review") == {"action": "review"}
    assert goal.parse_command("--replace --auto solve") == {"action": "auto", "text": "solve",
                                                            "replace": True}
    assert goal.parse_command("solve the task") == {"action": "text", "text": "solve the task"}
    for bad in ("--spec spec.json", "--replace --spec spec.json"):
        with pytest.raises(goal.GoalError):
            goal.parse_command(bad)
    assert goal.parse_command("off now") == {"action": "text", "text": "off now"}
    assert goal.parse_command("pause the simulation") == {"action": "text", "text": "pause the simulation"}
    for bad in ("--spec", "--spec   ", "--spec a b", "--spec 'unterminated"):
        with pytest.raises(goal.GoalError):
            goal.parse_command(bad)


@pytest.mark.parametrize("field,value", [
    ("version", 1),
    ("version", True),
    ("objective", ""),
    ("objective", 3),
    ("version", 2),
])
def test_spec_validation_rejects_bad_top_level_fields(isolated_home, tmp_path, field, value):
    project = tmp_path / "project"
    project.mkdir()
    spec = _base_spec("echo '{}'")
    spec[field] = value
    if field == "version" and value == 2:
        spec["objective"] = None
    path = _write_spec(project, spec)
    with pytest.raises(goal.GoalError):
        goal.load_spec(path, project)
    session_dir = tmp_path / "session"
    with pytest.raises(goal.GoalError):
        goal.start_spec(session_dir, path, cwd=project)
    assert goal.status(session_dir) is None


def test_spec_validation_rules_and_paths_are_checked_at_boundary(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "frozen.txt").write_text("keep", encoding="utf-8")
    evaluate = _metric_evaluator(project)
    base = _base_spec(evaluate)

    def expect_error(changes, message_part=""):
        spec = _merge(base, changes)
        path = _write_spec(project, spec)
        with pytest.raises(goal.GoalError) as caught:
            goal.load_spec(path, project)
        if message_part:
            assert message_part in str(caught.value)

    expect_error({"success": {"direction": "sideways"}}, "direction")
    expect_error({"success": {"target": True}}, "target")
    expect_error({"success": {"min_delta": -1}}, "min_delta")
    expect_error({"success": {"repeats": 0}}, "repeats")
    expect_error({"success": {"repeats": 21}}, "repeats")
    expect_error({"success": {"repeats": True}}, "repeats")
    expect_error({"success": {"timeout_s": 0}}, "timeout_s")
    expect_error({"success": {"repeats": 1, "timeout_s": float("inf")}}, "finite")
    expect_error({"success": {"artifact": "/etc/passwd"}}, "relative")
    expect_error({"success": {"artifact": "../outside.txt"}}, "inside")
    expect_error({"success": {"artifact": None, "evaluate": "echo {artifact}"}}, "{artifact}")
    expect_error({"success": {"validator": "echo {artifact}", "artifact": None}}, "{artifact}")
    expect_error({"brief": "missing.md"}, "does not exist")
    expect_error({"brief": "../brief.md"}, "inside")
    expect_error({"success": {"frozen_files": ["missing.txt"]}}, "does not exist")
    expect_error({"success": {"frozen_files": ["../x"]}}, "inside")
    expect_error({"budget": {"max_rounds": 0}}, "max_rounds")
    expect_error({"budget": {"max_rounds": True}}, "max_rounds")
    expect_error({"budget": {"max_cost_usd": -1}}, "max_cost_usd")
    expect_error({"budget": {"max_wall_clock_s": 0}}, "max_wall_clock_s")
    expect_error({"budget": {"deadline": "not-a-date"}}, "deadline")
    expect_error({"budget": {"on_no_progress": "explode"}}, "on_no_progress")
    expect_error({"review": {"allow_achieved": "yes"}}, "allow_achieved")
    expect_error({"review": {"every": 0}}, "every")
    expect_error({"review": {"every_seconds": 0}}, "every_seconds")
    expect_error({"review": {"every_cost_usd": -1}}, "every_cost_usd")
    expect_error({"directions": []}, "directions")
    expect_error({"rules": "no competitors"}, "rules")
    expect_error({"rules": ["valid", ""]}, "rules")
    expect_error({"rules": ["valid", 3]}, "rules")
    expect_error({"final": {"evaluate": "echo {}", "metric_key": "score", "direction": "up"}}, "direction")
    expect_error({"success": {"artifact": None},
                  "final": {"evaluate": "echo {artifact}", "metric_key": "score", "direction": "max"}},
                 "{artifact}")
    expect_error({"version": 2, "success": {"evaluate": ""}}, "evaluate")
    expect_error({"version": 2, "success": {"metric_key": ""}}, "metric_key")

    spec = _merge(base, {"success": {"frozen_files": ["frozen.txt"], "min_delta": 0},
                         "budget": {"deadline": "2030-01-02T03:04:05Z", "on_no_progress": "pause"},
                         "directions": ["one", "two"]})
    path = _write_spec(project, spec)
    loaded = goal.load_spec(path, project)
    assert loaded["success"]["repeats"] == 1 and loaded["success"]["min_delta"] == 0
    assert loaded["success"]["frozen_files"] == ["frozen.txt"]
    assert loaded["budget"]["deadline"] > 1_800_000_000
    assert loaded["directions"] == ["one", "two"]
    assert loaded["rules"] == [goal.DEFAULT_RULE]
    assert len(goal.load_spec(_write_spec(project, base), project)["directions"]) == 4
    custom_rules = goal.load_spec(_write_spec(project, _merge(base, {
        "rules": ["  Keep the data private.  ", "do not talk to other competitors"]})), project)
    assert custom_rules["rules"] == ["Keep the data private.", "do not talk to other competitors"]
    appended = goal.load_spec(_write_spec(project, _merge(base, {
        "rules": ["Keep the data private."]})), project)
    assert appended["rules"] == ["Keep the data private.", goal.DEFAULT_RULE]
    assert goal.load_spec(_write_spec(project, _merge(base, {"rules": []})), project)["rules"] == [
        goal.DEFAULT_RULE]


def test_start_spec_runs_baseline_records_artifact_ledger_and_frozen(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.25", encoding="utf-8")
    (project / "frozen.txt").write_text("fixed", encoding="utf-8")
    (project / "brief.md").write_text("Use the fast solver.\n", encoding="utf-8")
    (project / "validated.txt").write_text("", encoding="utf-8")
    validator = _write_script(project, "validate.py", (
        "import os\n"
        "from pathlib import Path\n"
        "Path(__file__).with_name('validated.txt').write_text(os.environ['GOAL_ARTIFACT'])\n"
    ))
    evaluator = _write_script(project, "eval.py", (
        "import json, os\n"
        "from pathlib import Path\n"
        "print('noise before json')\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n"
    ))
    spec = _merge(_base_spec(evaluator), {
        "objective": "raise the score",
        "brief": "brief.md",
        "success": {"validator": validator, "frozen_files": ["frozen.txt"], "repeats": 2},
    })
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / "session"
    state = goal.start_spec(session_dir, spec_path, cwd=project, cost_usd=2.0)

    assert state["version"] == 2 and state["text"] == "raise the score"
    assert state["active"] is True and state["achieved"] is False and state["stops"] == 0
    assert state["brief"] == "Use the fast solver.\n"
    assert state["frozen"] == {"frozen.txt": hashlib.sha256(b"fixed").hexdigest()}
    assert len(state["spec_hash"]) == 64
    assert state["baseline"]["valid"] is True and state["baseline"]["metric"] == 1.25
    assert state["best"]["metric"] == 1.25 and state["best"]["round"] == 0
    assert state["best"]["validated"] is True
    assert state["review_history"] == [] and state["reviewer_cost_usd"] == 0
    assert state["last_review_round"] == 0 and state["no_progress_rounds"] == 0

    record = json.loads((session_dir / ".state" / "goal" / "attempts" / "000" / "record.json").read_text())
    assert record["attempt"] == "000" and record["round"] == 0 and record["decision"] == "baseline"
    assert record["valid"] is True and record["metric"] == 1.25 and record["parent"] is None
    assert record["artifact"]["sha256"] == hashlib.sha256(b"1.25").hexdigest()
    assert record["artifact"]["size"] == 4 and record["artifact"]["copy"] == "attempts/000/artifact.txt"
    assert (session_dir / ".state" / "goal" / record["artifact"]["copy"]).read_text() == "1.25"
    assert record["validator"]["exit_code"] == 0
    assert record["evaluation"]["values"] == [1.25, 1.25] and record["evaluation"]["mean"] == 1.25
    assert record["frozen_ok"] is True and record["best_improved"] is True
    assert (project / "validated.txt").read_text() == str((project / "artifact.txt").resolve())
    ledger = _ledger(session_dir)
    assert len(ledger) == 1 and ledger[0] == record

    # A missing artifact still records an invalid baseline; the goal may create the artifact later.
    project2 = tmp_path / "project2"
    project2.mkdir()
    evaluate2 = _metric_evaluator(project2)
    spec2_path = _write_spec(project2, _base_spec(evaluate2), "spec2.json")
    session2 = tmp_path / "session2"
    state2 = goal.start_spec(session2, spec2_path, cwd=project2)
    assert state2["baseline"]["valid"] is False and "Artifact not found" in state2["baseline"]["error"]
    assert state2["best"] is None and state2["active"] is True
    records2 = _records(session2)
    assert records2[0]["decision"] == "invalid" and records2[0]["artifact"]["exists"] is False
    assert len(_ledger(session2)) == 1


def test_round_selection_keep_discard_invalid_and_parent_chain(isolated_home, tmp_path):
    session_dir, project, state, _ = _start(tmp_path, artifact="5.0",
                                            changes={"success": {"min_delta": 0.001}})
    assert state["best"]["metric"] == 5.0
    _set_artifact(project, "5.0005")
    first = goal.advance(session_dir)
    assert first["action"] == "continue"
    state = goal.status(session_dir)
    assert state["stops"] == 1 and state["no_progress_rounds"] == 1
    assert state["best"]["metric"] == 5.0 and state["best"]["round"] == 0
    records = _records(session_dir)
    assert records[1]["decision"] == "discard" and records[1]["parent"] == 0
    assert records[1]["metric"] == 5.0005 and records[1]["best_improved"] is False
    assert abs(records[1]["delta"] - 0.0005) < 1e-9

    _set_artifact(project, "6.0")
    second = goal.advance(session_dir)
    state = goal.status(session_dir)
    assert state["stops"] == 2 and state["no_progress_rounds"] == 0
    assert state["best"]["metric"] == 6.0 and state["best"]["round"] == 2
    records = _records(session_dir)
    assert records[2]["decision"] == "keep" and records[2]["best_improved"] is True
    assert records[2]["parent"] == 0 and abs(records[2]["delta"] - 1.0) < 1e-9
    assert records[2]["fingerprint"] == records[2]["artifact"]["sha256"]
    assert len(second["message"]) > 0

    _set_artifact(project, "5.5")
    goal.advance(session_dir)
    records = _records(session_dir)
    assert records[3]["decision"] == "discard" and records[3]["parent"] == 2
    assert records[3]["duplicate_of"] is None

    _set_artifact(project, "6.0")       # same bytes as attempt 002: generic sha duplicate
    goal.advance(session_dir)
    records = _records(session_dir)
    assert records[4]["decision"] == "discard" and records[4]["duplicate_of"] == "002"


def test_crash_retry_does_not_mark_round_as_its_own_duplicate(isolated_home, tmp_path):
    session_dir, project, _state, _spec = _start(tmp_path)
    saved_state = goal.state_path(session_dir).read_text(encoding="utf-8")   # baseline 000 only
    _set_artifact(project, "3.0")
    goal.advance(session_dir)           # attempt 001 reaches the ledger, then the process dies
    goal.state_path(session_dir).write_text(saved_state, encoding="utf-8")
    goal.advance(session_dir)
    records = _records(session_dir)
    retried = [rec for rec in records if rec["attempt"] == "001"]
    assert len(retried) == 1 and retried[0]["metric"] == 3.0 and retried[0]["duplicate_of"] is None
    assert goal.verify(session_dir)["ok"]

    # A deterministic validator failure marks the round invalid and counts as no progress.
    validator = _write_script(project, "reject.py", (
        "import os, sys\nfrom pathlib import Path\n"
        "sys.exit(1 if Path(os.environ['GOAL_ARTIFACT']).read_text().strip() == 'bad' else 0)\n"
    ))
    # Swap in a validator through a new goal so the spec snapshot stays frozen.
    session2, project2, _, _ = _start(tmp_path, artifact="1.0", name="second",
                                      changes={"success": {"validator": validator}})
    _set_artifact(project2, "bad")
    result = goal.advance(session2)
    assert result["action"] == "continue"
    rec = _records(session2)[1]
    assert rec["decision"] == "invalid" and rec["valid"] is False
    assert "Validator failed" in rec["error"] and rec["validator"]["exit_code"] == 1
    assert goal.status(session2)["no_progress_rounds"] == 1


def test_round_selection_min_direction_min_delta(isolated_home, tmp_path):
    session_dir, project, state, _ = _start(tmp_path, artifact="10.0",
                                            changes={"success": {"direction": "min", "min_delta": 0.5}})
    _set_artifact(project, "9.6")
    goal.advance(session_dir)
    rec = _records(session_dir)[1]
    assert rec["decision"] == "discard" and rec["metric"] == 9.6
    assert goal.status(session_dir)["best"]["metric"] == 10.0
    _set_artifact(project, "9.4")
    goal.advance(session_dir)
    rec = _records(session_dir)[2]
    assert rec["decision"] == "keep" and rec["metric"] == 9.4
    state = goal.status(session_dir)
    assert state["best"]["metric"] == 9.4 and state["best"]["round"] == 2
    assert rec["direction"] == "min"


def test_round_activity_context_and_reviewer_summary_show_waste(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": json.dumps({"verdict": "steer", "reason": "stop polling",
                                                 "advice": "Run experiments in background."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, project, _, _ = _start(tmp_path, artifact="1.0", name="activity", changes={
            "review": {"every": 2, "allow_achieved": False, "stall_rounds": None},
        })
        log = session_dir / "log"
        log.mkdir(parents=True, exist_ok=True)
        events = [
            {"kind": "tool_call", "ts": 101, "args": json.dumps({"command": "sleep 800; tail log",
                                                                 "description": "Wait for sweep"})},
            {"kind": "tool_result", "ts": 102, "duration_s": 800.0, "exit_code": 0, "killed": False},
            {"kind": "tool_call", "ts": 103, "args": json.dumps({"command": "python3 search.py",
                                                                 "description": "Search scored_0001"})},
            {"kind": "tool_result", "ts": 104, "duration_s": 120.0, "exit_code": 0, "killed": False},
            {"kind": "tool_call", "ts": 105, "args": json.dumps({"command": "python3 search.py"})},
            {"kind": "tool_result", "ts": 106, "duration_s": 3.0, "exit_code": 2, "killed": False},
            {"kind": "assistant", "ts": 107, "text": "Ran a full search and found one candidate."},
            {"kind": "tool_outputs_pruned", "ts": 108, "chars_saved": 500, "arguments_saved": 70,
             "reasoning_saved": 900},
        ]
        (log / "journal.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        (session_dir / "transcript.json").write_text(json.dumps({"items": [
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "done", "reasoning_content": "r" * 100,
             "tool_calls": [{"id": "a", "type": "function",
                             "function": {"name": "bash", "arguments": "x" * 40}}]},
            {"role": "tool", "tool_call_id": "a", "content": "o" * 30},
        ]}), encoding="utf-8")
        meta = session_dir / ".state" / "meta.json"
        meta.write_text(json.dumps({"turn": 3, "input_tokens": 12000, "cached_tokens": 9000,
                                    "output_tokens": 400, "model_calls": 4, "tool_calls": 6,
                                    "cost_usd": 0.02, "cost_known": True}), encoding="utf-8")
        _set_artifact(project, "1.5")
        goal.advance(session_dir)
        first = _records(session_dir)[1]
        assert first["poll_calls"] == 1 and first["poll_wait_s"] == 800.0
        assert first["experiment_calls"] == 1 and first["experiment_s"] == 120.0
        assert first["failed_tool_calls"] == 1 and first["repeated_tool_calls"] == 1
        assert first["method"] == "Search scored_0001"
        assert first["change_summary"] == "Ran a full search and found one candidate."
        assert first["eval_s"] >= 0
        assert first["delta_vs_best"] == 0.5
        assert first["pruned"] == {"tool_output": 500, "tool_args": 70, "reasoning": 900}
        assert first["context"]["reasoning"] == 100 and first["context"]["tool_args"] == 40
        assert first["context"]["tool_output"] == 30 and first["context"]["assistant_text"] == 4

        state = goal.status(session_dir)
        summary = goal._state_summary(state)
        for part in ("Last round activity: polling 1 calls/800s", "long experiments 1 calls/120s",
                     "1 failed tools", "1 repeated commands", "evaluator",
                     "pruned chars: tool_output=500, tool_args=70, reasoning=900",
                     "Context retained (chars): reasoning=100, tool_args=40, tool_output=30",
                     "Last method: Search scored_0001 | change: Ran a full search",
                     "Recent window:", "Since best:"):
            assert part in summary, part

        with open(log / "journal.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": "tool_call", "ts": 201, "args": json.dumps(
                {"command": "sleep 30; tail log"})}) + "\n")
            f.write(json.dumps({"kind": "tool_result", "ts": 202, "duration_s": 30.0,
                                "exit_code": 0}) + "\n")
            f.write(json.dumps({"kind": "tool_outputs_pruned", "ts": 203, "chars_saved": 50}) + "\n")
        meta.write_text(json.dumps({"turn": 5, "input_tokens": 20000, "cached_tokens": 14000,
                                    "output_tokens": 600, "model_calls": 6, "tool_calls": 8,
                                    "cost_usd": 0.05, "cost_known": True}), encoding="utf-8")
        _set_artifact(project, "2.0")
        goal.advance(session_dir)
        state = goal.status(session_dir)
        summary = goal._state_summary(state)
        for part in ("Last round activity: polling 1 calls/30s", "Recent window:", "Since best:"):
            assert part in summary, part
        last = state["last_eval"]
        assert last["method"] is None
        assert "reviewer_time_s" in state and state["reviewer_time_s"] >= 0
        assert state["review_history"][-1]["duration_s"] >= 0
        sent = json.dumps(reviewer.requests[0])
        assert "Recent window:" in sent and "Last round activity:" in sent
        assert "Context retained (chars)" in sent and "pruned chars:" in sent
        assert "delta_vs_best" in sent
        assert goal.verify(session_dir)["ok"] is True
    finally:
        reviewer.close()


def test_boundary_cut_with_an_unchanged_artifact_is_a_checkpoint_not_no_progress(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="5.0", name="checkpoint",
                                        changes={"review": {"every": None, "allow_achieved": False,
                                                             "stall_rounds": None}})
    goal.advance(session_dir)
    state = goal.status(session_dir)
    assert state["no_progress_rounds"] == 1 and "checkpoint" not in (_records(session_dir)[1] or {})

    log = session_dir / "log"
    log.mkdir(parents=True, exist_ok=True)
    with open(log / "journal.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "goal_round_boundary", "reason": "seconds",
                            "ts": state["last_round_at"] + 1}) + "\n")
    goal.advance(session_dir)
    record = _records(session_dir)[2]
    assert record["decision"] == "discard" and record["checkpoint"] == "seconds"
    state = goal.status(session_dir)
    assert state["no_progress_rounds"] == 1
    assert state["last_eval"]["checkpoint"] == "seconds"
    assert goal.continuation(state) == "Target: not set\nkeep going, don't give up."
    assert goal.verify(session_dir)["ok"] is True

    # A round that ends on its own without a boundary or an artifact change still counts.
    (log / "journal.jsonl").write_text("", encoding="utf-8")
    goal.advance(session_dir)
    record = _records(session_dir)[3]
    assert "checkpoint" not in record
    assert goal.status(session_dir)["no_progress_rounds"] == 2


def test_round_selection_min_delta_counts_a_gain_equal_to_the_threshold(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="123508.0", name="incl",
                                        changes={"success": {"direction": "min", "min_delta": 1.0}})
    _set_artifact(project, "123507.0")
    goal.advance(session_dir)
    rec = _records(session_dir)[1]
    assert rec["decision"] == "keep" and rec["metric"] == 123507.0
    assert rec["delta"] == -1.0 and rec["best_improved"] is True
    assert goal.status(session_dir)["best"]["metric"] == 123507.0

    _set_artifact(project, "123507.0")
    goal.advance(session_dir)
    rec = _records(session_dir)[2]
    assert rec["decision"] == "discard" and rec["delta"] == 0.0

    max_dir, max_project, _, _ = _start(tmp_path, artifact="100.0", name="maxes",
                                        changes={"success": {"direction": "max", "min_delta": 1.0}})
    _set_artifact(max_project, "100.5")
    goal.advance(max_dir)
    assert _records(max_dir)[1]["decision"] == "discard"
    _set_artifact(max_project, "101.0")
    goal.advance(max_dir)
    rec = _records(max_dir)[2]
    assert rec["decision"] == "keep" and rec["delta"] == 1.0

    zero_dir, zero_project, _, _ = _start(tmp_path, artifact="5.0", name="zero",
                                          changes={"success": {"direction": "max", "min_delta": 0}})
    _set_artifact(zero_project, "5.0")
    goal.advance(zero_dir)
    assert _records(zero_dir)[1]["decision"] == "discard"
    _set_artifact(zero_project, "5.1")
    goal.advance(zero_dir)
    assert _records(zero_dir)[2]["decision"] == "keep"

    default_dir, default_project, _, _ = _start(tmp_path, artifact="1.0", name="tolerance")
    _set_artifact(default_project, "1.000000000001")
    goal.advance(default_dir)
    assert _records(default_dir)[1]["decision"] == "discard"


def test_structural_dedup_py_ignores_comments_and_docstrings(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    artifact = project / "solver.py"
    artifact.write_text('def solve():\n    """first doc"""\n    return 1\n# one comment\n', encoding="utf-8")
    evaluator = _write_script(project, "eval.py", "import json\nprint(json.dumps({'score': 1}))\n")
    spec = _merge(_base_spec(evaluator), {"success": {"artifact": "solver.py"}})
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / "session"
    state = goal.start_spec(session_dir, spec_path, cwd=project)
    baseline_fp = state["best"]["fingerprint"]
    assert baseline_fp and len(baseline_fp) == 64

    artifact.write_text('# another comment\ndef solve():\n    """second doc"""\n    return 1\n', encoding="utf-8")
    goal.advance(session_dir)
    rec = _records(session_dir)[1]
    assert rec["fingerprint"] == baseline_fp and rec["duplicate_of"] == "000"
    assert rec["artifact"]["sha256"] != rec["fingerprint"]

    artifact.write_text('# comment\ndef solve():\n    """doc"""\n    return 2\n', encoding="utf-8")
    goal.advance(session_dir)
    rec2 = _records(session_dir)[2]
    assert rec2["fingerprint"] != baseline_fp and rec2["duplicate_of"] is None


def test_frozen_file_change_records_invalid_and_pauses(isolated_home, tmp_path):
    project2 = tmp_path / "frozen-project"
    project2.mkdir()
    (project2 / "artifact.txt").write_text("1.0", encoding="utf-8")
    (project2 / "frozen.txt").write_text("original", encoding="utf-8")
    evaluate = _metric_evaluator(project2)
    spec = _merge(_base_spec(evaluate), {"success": {"frozen_files": ["frozen.txt"]}})
    spec_path = _write_spec(project2, spec)
    session2 = tmp_path / "frozen-session"
    goal.start_spec(session2, spec_path, cwd=project2)
    (project2 / "frozen.txt").write_text("tampered", encoding="utf-8")
    decision = goal.advance(session2)
    assert decision["action"] == "paused"
    state = goal.status(session2)
    assert state["active"] is False and state["paused_reason"] == "frozen_files_changed"
    record = _records(session2)[1]
    assert record["valid"] is False and record["decision"] == "invalid"
    assert record["frozen_ok"] is False and "frozen.txt" in record["error"]
    assert record["frozen_changed"] == ["frozen.txt"]
    assert record["evaluation"] is None
    assert goal.advance(session2)["action"] == "none"
    shown = goal.present(state)
    assert shown["paused_reason"] == "frozen_files_changed"
    assert "reason frozen_files_changed" in goal.describe(shown)


def test_validator_and_evaluator_failures_timeout_nonjson_and_repeats(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")

    def start_with(body: str, changes: dict | None = None, name: str = "session"):
        evaluator = _write_script(project, "eval.py", body)
        spec = _merge(_base_spec(evaluator), changes or {})
        path = _write_spec(project, spec)
        session_dir = tmp_path / name
        goal.start_spec(session_dir, path, cwd=project)
        return session_dir

    bad = start_with("import sys\nsys.exit(3)\n", name="nonzero")
    goal.advance(bad)
    rec = _records(bad)[1]
    assert rec["decision"] == "invalid" and "Evaluator failed (exit 3)" in rec["error"]
    assert rec["evaluation"]["runs"][0]["exit_code"] == 3

    timed = start_with("import time\ntime.sleep(5)\n", {"success": {"timeout_s": 0.2}}, name="timeout")
    started = time.monotonic()
    goal.advance(timed)
    assert time.monotonic() - started < 4
    rec = _records(timed)[1]
    assert rec["decision"] == "invalid" and "timed out" in rec["error"]
    assert rec["evaluation"]["runs"][0]["timed_out"] is True

    not_json = start_with("print('hello')\n", name="notjson")
    goal.advance(not_json)
    assert "did not include JSON metric" in _records(not_json)[1]["error"]

    bool_metric = start_with("import json\nprint(json.dumps({'score': True}))\n", name="boolmetric")
    goal.advance(bool_metric)
    assert "not a number" in _records(bool_metric)[1]["error"]

    string_metric = start_with("import json\nprint(json.dumps({'score': '1.0'}))\n", name="stringmetric")
    goal.advance(string_metric)
    assert "not a number" in _records(string_metric)[1]["error"]

    nan_metric = start_with("print('{\"score\": NaN}')\n", name="nanmetric")
    goal.advance(nan_metric)
    assert "not finite" in _records(nan_metric)[1]["error"]

    validator = _write_script(project, "bad_validator.py", "import sys\nsys.exit(2)\n")
    val = start_with("import json\nprint(json.dumps({'score': 1}))\n",
                     {"success": {"validator": validator}}, name="validator")
    result = goal.advance(val)
    assert result["action"] == "continue"
    rec = _records(val)[1]
    assert rec["decision"] == "invalid" and "Validator failed (exit 2)" in rec["error"]
    assert rec["validator"]["exit_code"] == 2

    seq = _write_script(project, "seq_eval.py", (
        "import json\nfrom pathlib import Path\n"
        "p = Path(__file__).with_name('seq.txt')\n"
        "n = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1))\n"
        "values = [1.0, 2.0, 3.0]\n"
        "print('log line')\n"
        "print(json.dumps({'score': values[n % 3]}))\n"
    ))
    repeated = start_with("unused", {"success": {"evaluate": seq, "repeats": 3, "min_delta": 0}}, name="repeats")
    rec = _records(repeated)[0]
    assert rec["valid"] is True and rec["metric"] == 2.0
    assert rec["evaluation"]["values"] == [1.0, 2.0, 3.0]
    assert abs(rec["evaluation"]["std"] - (2 / 3) ** 0.5) < 1e-9
    assert len(rec["evaluation"]["runs"]) == 3

    changed = _write_script(project, "mutate_eval.py", (
        "import json, os\nfrom pathlib import Path\n"
        "p = Path(os.environ['GOAL_ARTIFACT'])\n"
        "p.write_text(p.read_text() + 'x')\n"
        "print(json.dumps({'score': 9.0}))\n"
    ))
    mutated = start_with("unused", {"success": {"evaluate": changed}}, name="mutated")
    goal.advance(mutated)
    rec = _records(mutated)[1]
    assert rec["decision"] == "invalid" and rec["metric"] is None
    assert "Artifact changed during evaluation" in rec["error"]


def test_target_achievement_by_check_and_final_one_shot(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="1.0",
                                        changes={"success": {"target": 2.0}})
    _set_artifact(project, "2.0")
    result = goal.advance(session_dir)
    assert result["action"] == "achieved" and result["message"] == goal.ACHIEVED
    state = goal.status(session_dir)
    assert state["achieved_by"] == "check" and state["active"] is False and state["achieved"] is True
    assert goal.advance(session_dir)["action"] == "none"

    # Final gate passes: achieved by final, marker and final.json written, cannot rerun.
    project2 = tmp_path / "final"
    project2.mkdir()
    (project2 / "artifact.txt").write_text("1.0", encoding="utf-8")
    eval2 = _metric_evaluator(project2)
    final_eval = _write_script(project2, "final_eval.py", (
        "import json\nprint(json.dumps({'final_score': 3.0}))\n"
    ))
    spec = _merge(_base_spec(eval2), {
        "success": {"target": 2.0},
        "final": {"evaluate": final_eval, "metric_key": "final_score", "direction": "max",
                  "target": 2.5, "timeout_s": 5},
    })
    path2 = _write_spec(project2, spec, "spec2.json")
    session2 = tmp_path / "final-session"
    goal.start_spec(session2, path2, cwd=project2)
    (project2 / "artifact.txt").write_text("2.0", encoding="utf-8")
    result = goal.advance(session2)
    assert result["action"] == "achieved"
    state2 = goal.status(session2)
    assert state2["achieved_by"] == "final" and state2["achieved"] is True
    assert (session2 / ".state" / "goal" / "final.started").exists()
    final_json = json.loads((session2 / ".state" / "goal" / "final.json").read_text())
    assert final_json["passed"] is True and final_json["metric"] == 3.0
    assert goal.run_final(session2)["action"] == "error"
    assert goal.advance(session2)["action"] == "none"

    # Final fails its target: stopped final_failed, marker still one-shot.
    project3 = tmp_path / "final-fail"
    project3.mkdir()
    (project3 / "artifact.txt").write_text("1.0", encoding="utf-8")
    eval3 = _metric_evaluator(project3)
    final3 = _write_script(project3, "final_eval.py", "import json\nprint(json.dumps({'final_score': 1.0}))\n")
    spec3 = _merge(_base_spec(eval3), {
        "success": {"target": 2.0},
        "final": {"evaluate": final3, "metric_key": "final_score", "direction": "max",
                  "target": 2.5, "timeout_s": 5},
    })
    path3 = _write_spec(project3, spec3, "spec3.json")
    session3 = tmp_path / "final-fail-session"
    goal.start_spec(session3, path3, cwd=project3)
    (project3 / "artifact.txt").write_text("2.0", encoding="utf-8")
    result = goal.advance(session3)
    assert result["action"] == "stopped"
    state3 = goal.status(session3)
    assert state3["stopped_reason"] == "final_failed" and state3["achieved"] is False
    assert goal.run_final(session3)["action"] == "error"


def test_run_final_uses_best_artifact_snapshot_not_later_worse_workspace(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    artifact = project / "artifact.txt"
    artifact.write_text("1.0", encoding="utf-8")
    evaluator = _write_script(project, "eval.py", (
        "import json, os\nfrom pathlib import Path\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n"
    ))
    final_eval = _write_script(project, "final.py", (
        "import json, os\nfrom pathlib import Path\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n"
    ))
    spec = _merge(_base_spec(evaluator), {
        "final": {"evaluate": final_eval, "metric_key": "score", "direction": "max",
                  "target": 2.0, "timeout_s": 5},
    })
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / "session"
    goal.start_spec(session_dir, spec_path, cwd=project)
    artifact.write_text("3.0", encoding="utf-8")
    goal.advance(session_dir)
    artifact.write_text("0.5", encoding="utf-8")   # a later worse round overwrites the workspace
    goal.advance(session_dir)
    result = goal.run_final(session_dir)
    assert result["action"] == "achieved"
    assert result["final"]["metric"] == 3.0
    assert goal.status(session_dir)["achieved_by"] == "final"


def test_budgets_rounds_cost_wall_clock_deadline_and_no_progress(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="2.0",
                                        changes={"budget": {"max_rounds": 1}})
    _set_artifact(project, "3.0")
    result = goal.advance(session_dir)
    assert result["action"] == "stopped"
    state = goal.status(session_dir)
    assert state["stopped_reason"] == "max_rounds" and state["active"] is False
    assert len(_records(session_dir)) == 2

    cost_dir, cost_project, _, _ = _start(tmp_path, artifact="1.0", name="cost",
                                          changes={"budget": {"max_cost_usd": 2.0}})
    _set_artifact(cost_project, "2.0")
    assert goal.advance(cost_dir, cost_usd=1.5)["action"] == "continue"
    assert goal.advance(cost_dir, cost_usd=2.5)["action"] == "stopped"
    assert goal.status(cost_dir)["stopped_reason"] == "max_cost_usd"

    skip_dir, skip_project, _, _ = _start(tmp_path, artifact="1.0", name="skipcost",
                                          changes={"budget": {"max_cost_usd": 0.01}})
    _set_artifact(skip_project, "2.0")
    assert goal.advance(skip_dir, cost_usd=None)["action"] == "continue"

    wall_dir, wall_project, _, _ = _start(tmp_path, artifact="1.0", name="wall",
                                           changes={"budget": {"max_wall_clock_s": 30}})
    state = goal.status(wall_dir)
    state["created"] = time.time() - 100
    goal.write(wall_dir, state)
    _set_artifact(wall_project, "2.0")
    assert goal.advance(wall_dir)["action"] == "stopped"
    assert goal.status(wall_dir)["stopped_reason"] == "max_wall_clock_s"

    deadline_dir, deadline_project, _, _ = _start(tmp_path, artifact="1.0", name="deadline",
                                                   changes={"budget": {"deadline": time.time() - 5}})
    _set_artifact(deadline_project, "2.0")
    assert goal.advance(deadline_dir)["action"] == "stopped"
    assert goal.status(deadline_dir)["stopped_reason"] == "deadline"

    for policy, expected_action, expected_reason in (
            ("notify", "continue", None),
            ("pause", "paused", "no_progress"),
            ("stop", "stopped", "no_progress")):
        name = "npr-" + policy
        npr_dir, npr_project, _, _ = _start(tmp_path, artifact="1.0", name=name, changes={
            "budget": {"max_no_progress_rounds": 2, "on_no_progress": policy},
            "review": {"every": None},
        })
        _set_artifact(npr_project, "1.0")
        first = goal.advance(npr_dir)
        assert first["action"] == "continue"
        second = goal.advance(npr_dir)
        assert second["action"] == expected_action
        state = goal.status(npr_dir)
        assert state["no_progress_rounds"] == 2
        if policy == "notify":
            assert "No progress" in second.get("detail", "")
            assert state["active"] is True and state["paused_reason"] is None
        elif policy == "pause":
            assert state["paused_reason"] == expected_reason and state["active"] is False
        else:
            assert state["stopped_reason"] == expected_reason and state["active"] is False


def test_round_records_wall_time_tokens_calls_and_cost_for_the_reviewer(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": json.dumps({"verdict": "steer", "reason": "try again",
                                                 "advice": "Try approach A."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, project, _, _ = _start(tmp_path, artifact="1.0", name="usage", changes={
            "review": {"every": 2, "allow_achieved": False, "stall_rounds": None},
        })
        meta = session_dir / ".state" / "meta.json"
        meta.write_text(json.dumps({
            "turn": 4, "input_tokens": 1000, "cached_tokens": 600, "output_tokens": 200,
            "model_calls": 3, "tool_calls": 5, "bash_calls": 5, "model_latency_s": 12.5,
            "cost_usd": 0.01, "cost_known": True,
        }), encoding="utf-8")
        _set_artifact(project, "2.0")
        goal.advance(session_dir)
        first = _records(session_dir)[1]
        assert first["elapsed_s"] >= 0
        assert first["usage"]["input_tokens"] == 1000 and first["usage"]["cached_tokens"] == 600
        assert first["usage"]["output_tokens"] == 200 and first["usage"]["tool_calls"] == 5
        assert abs(first["usage"]["cost_usd"] - 0.01) < 1e-9

        meta.write_text(json.dumps({
            "turn": 9, "input_tokens": 3000, "cached_tokens": 1800, "output_tokens": 500,
            "model_calls": 7, "tool_calls": 10, "bash_calls": 10, "model_latency_s": 20.0,
            "cost_usd": 0.03, "cost_known": True,
        }), encoding="utf-8")
        _set_artifact(project, "3.0")
        goal.advance(session_dir)
        second = _records(session_dir)[2]
        assert second["usage"]["input_tokens"] == 2000 and second["usage"]["cached_tokens"] == 1200
        assert second["usage"]["output_tokens"] == 300 and second["usage"]["tool_calls"] == 5
        assert second["usage"]["model_calls"] == 4
        assert abs(second["usage"]["cost_usd"] - 0.02) < 1e-9

        state = goal.status(session_dir)
        summary = goal._state_summary(state)
        assert "tokens and calls so far: 3,000 input (1,800 cached, 1,200 uncached" in summary
        assert "~429/call" in summary
        assert "500 output; 7 model calls; 10 tool calls (10 bash)" in summary
        assert "cost $0.0300" in summary
        assert "Last round:" in summary and "s wall" in summary
        assert "Since best:" in summary
        assert "Recent window:" in summary
        assert len(reviewer.requests) == 1
        sent = json.dumps(reviewer.requests[0])
        for part in ("tokens and calls so far", "3,000 input (1,800 cached", "1,200 uncached",
                     "500 output", "7 model calls", "10 tool calls", "cost $0.0300", "Last round:",
                     "Recent window:"):
            assert part in sent, part
        assert "elapsed_s" in sent and "usage" in sent
    finally:
        reviewer.close()


def test_structured_initial_and_continuation_messages_keep_legacy_unchanged(isolated_home, tmp_path):
    legacy = ("Goal: finish kaggle\n\n"
              "Work toward this goal until it is achieved. Research, run experiments, summarize the results, and "
              "start the next experiment; do not stop early.")
    assert goal.initial_message("finish kaggle") == legacy
    assert goal.initial_message("finish kaggle", {"text": "finish kaggle", "active": True}) == legacy
    assert goal.continuation(None) == goal.KEEP_GOING
    assert goal.continuation({"text": "x", "active": True, "stops": 2}) == goal.KEEP_GOING

    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    (project / "brief.md").write_text("Try small steps.\n", encoding="utf-8")
    validator = _write_script(project, "validate.py", "pass\n")
    evaluator = _metric_evaluator(project)
    spec = _merge(_base_spec(evaluator), {
        "brief": "brief.md",
        "success": {"validator": validator, "target": 3.0, "frozen_files": ["frozen.txt"]},
        "budget": {"max_rounds": 5, "max_wall_clock_s": 45, "max_no_progress_rounds": 2},
        "directions": ["Direction A", "Direction B"],
    })
    (project / "frozen.txt").write_text("frozen", encoding="utf-8")
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / "session"
    state = goal.start_spec(session_dir, spec_path, cwd=project)
    message = goal.initial_message(state["text"], state)
    for part in ("raise the score", "Try small steps.", "artifact.txt", validator,
                 "Rules:", goal.DEFAULT_RULE,
                 "evaluator.py", "score", "max", "Target: 3.0", "frozen.txt",
                 "Baseline: metric 1.0", "5 rounds", "45s", "2 no-progress rounds",
                 "Work toward this goal until it is achieved."):
        assert part in message

    first = goal.continuation(state)
    assert first == "Target: score max 3.0\nkeep going, don't give up."
    state["stops"] = 1
    state["best"]["metric"] = 2.5
    state["last_eval"] = {"decision": "keep", "metric": 2.5, "delta": 1.5, "error": None}
    state["no_progress_rounds"] = 0
    state["advice"] = {"round": 1, "text": "Vectorize the inner loop.",
                       "expires_after_round": 3}
    cont = goal.continuation(state)
    assert cont == ("Target: score max 3.0\nReviewer advice: Vectorize the inner loop.\n"
                    "keep going, don't give up.")
    state["stops"] = 2
    later = goal.continuation(state)
    assert later == "Target: score max 3.0\nkeep going, don't give up."


def test_continuation_sends_only_target_advice_and_keep_going(isolated_home, tmp_path):
    session_dir, _, _, _ = _start(tmp_path, name="rules-once", changes={
        "success": {"target": 4.0},
        "review": {"every": None, "allow_achieved": False, "stall_rounds": None}})
    first = goal.advance(session_dir)
    assert first["message"] == "Target: score max 4.0\nkeep going, don't give up."
    second = goal.advance(session_dir)
    assert second["message"] == first["message"]
    state = goal.status(session_dir)
    state["spec"]["rules"] = ["Keep experiments in the workspace."]
    goal.write(session_dir, state)
    changed = goal.advance(session_dir)
    assert changed["message"] == first["message"]
    assert "Rules" not in changed["message"]


def test_auto_starts_in_setup_and_records_contract_pending(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    session_dir = tmp_path / "auto-pending"
    state = goal.start_auto(session_dir, "raise the score", cwd=project)
    assert state["mode"] == "setup" and state["contract_pending"] is True
    message = goal.initial_message(state["text"], state)
    assert message.startswith("Goal: raise the score") and "goal/spec.json" in message
    assert "Do not stop to ask for a contract first" not in message
    (project / "HANDOFF.md").write_text("handoff", encoding="utf-8")
    assert goal.initial_message(state["text"], state) == "Goal: raise the score"
    decision = goal.advance(session_dir)
    assert decision["action"] == "continue" and "contract pending" in decision["detail"].lower()
    state = goal.status(session_dir)
    assert state["stops"] == 1 and state["contract_pending"] is True and state["mode"] == "setup"
    ledger = _ledger(session_dir)
    assert ledger[-1]["decision"] == "contract_pending"


def test_continuation_keeps_only_target_when_objective_is_long(isolated_home):
    state = {
        "version": 2, "text": "Long objective " + "x" * 500 + " prose baseline 123499", "stops": 1,
        "spec": {"success": {"metric_key": "score", "direction": "min", "target": 118117,
                             "min_delta": 1}, "budget": {}},
        "baseline": {"attempt": "000", "valid": True, "metric": 123488},
        "best": {"metric": 123429, "round": 1}, "last_eval": {"decision": "keep", "metric": 123429},
    }
    text = goal.continuation(state)
    assert text == "Target: score min 118117\nkeep going, don't give up."
    assert "123488" not in text and "123429" not in text and "Long objective" not in text


def test_reviewer_achieved_stops_goal_mode_by_default(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "achieved", "reason": "target met", "advice": "", "opinion": "",
        "suggestions": [], "file_state": "final artifact ready",
        "research_state": "score reached target"})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        project = tmp_path / "project"
        project.mkdir()
        (project / "artifact.txt").write_text("1.0", encoding="utf-8")
        spec = _base_spec(_metric_evaluator(project))
        spec["review"] = {"every": 1, "stall_rounds": None}
        spec_path = _write_spec(project, spec)
        session_dir = tmp_path / "session"
        state = goal.start_spec(session_dir, spec_path, cwd=project)
        assert state["spec"]["review"]["allow_achieved"] is True
        decision = goal.advance(session_dir)
        assert decision["action"] == "achieved"
        state = goal.status(session_dir)
        assert state["active"] is False and state["achieved"] is True
        assert state["achieved_by"] == "reviewer"
        assert goal.advance(session_dir)["action"] == "none"
    finally:
        reviewer.close()


def test_reviewer_v2_structured_verdicts_triggers_and_cost(isolated_home, tmp_path):
    script = [
        {"content": '```json\n{"verdict":"steer","reason":"try faster","advice":"use a vector"}\n```'},
        {"content": '{"verdict":"stalled","reason":"no movement","advice":"change approach"}'},
        {"content": '{"verdict":"needs_human","reason":"need an API key","advice":""}'},
    ]
    reviewer = FakeChat(script, usage={"prompt_tokens": 1000, "completion_tokens": 50, "cost": 0.25})
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, project, state, _ = _start(tmp_path, artifact="1.0", changes={
            "review": {"every": 2, "allow_achieved": False, "stall_rounds": None},
        })
        assert state["reviewer_cost_usd"] == 0.0
        # Round 1: no review yet.
        first = goal.advance(session_dir)
        assert first["action"] == "continue" and len(reviewer.requests) == 0
        # Round 2: periodic review steers, stores advice shown once in the continuation.
        second = goal.advance(session_dir)
        assert second["action"] == "continue"
        assert "use a vector" in second["message"]
        state = goal.status(session_dir)
        assert state["reviews"] == 1 and state["last_review"] == "steer"
        assert state["last_review_round"] == 2
        assert state["advice"]["round"] == 2 and state["advice"]["text"] == "use a vector"
        assert state["advice"]["expires_after_round"] == 4
        assert state["reviewer_cost_usd"] == 0.25 and state["reviewer_failures"] == 0
        assert state["review_history"][0]["verdict"] == "steer"
        assert state["review_history"][0]["round"] == 2
        shown = goal.present(state, cost_usd=1.0)
        assert shown["cost_usd"] == 1.25
        assert len(reviewer.requests) == 1
        sent = json.dumps(reviewer.requests[0])
        assert "Supervisor state summary" in sent and "UNTRUSTED_DATA" in sent
        assert "artifact.txt" in sent or "Files:" in sent

        # Round 3: no periodic review; the round carries only the target and keep-going line.
        third = goal.advance(session_dir)
        assert third["message"] == "Target: not set\nkeep going, don't give up."
        assert len(reviewer.requests) == 1

        # Round 4: stalled under notify continues with a warning and stores advice.
        fourth = goal.advance(session_dir)
        assert fourth["action"] == "continue" and "stall" in fourth.get("detail", "").lower()
        state = goal.status(session_dir)
        assert state["last_review"] == "stalled"
        assert state["advice"]["round"] == 4 and state["advice"]["text"] == "change approach"
        assert state["reviewer_cost_usd"] == 0.5

        # Round 6: needs_human pauses the goal.
        fifth = goal.advance(session_dir)
        assert fifth["action"] == "continue" and len(reviewer.requests) == 2
        sixth = goal.advance(session_dir)
        assert sixth["action"] == "paused"
        state = goal.status(session_dir)
        assert state["active"] is False and state["paused_reason"].startswith("needs_human:")
        assert "API key" in state["paused_reason"]
        assert len(reviewer.requests) == 3
        assert state["reviewer_cost_usd"] == 0.75
    finally:
        reviewer.close()


def test_review_audit_keeps_every_review_and_records_trigger_and_cost(isolated_home, tmp_path):
    script = [{"content": '{"verdict":"continue","reason":"ok","advice":""}'} for _ in range(6)]
    reviewer = FakeChat(script, usage={"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.01})
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, changes={
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None}})
        for _ in range(6):
            assert goal.advance(session_dir)["action"] == "continue"
        state = goal.status(session_dir)
        assert len(state["review_history"]) == 5
        assert len(state["review_audit"]) == 6
        assert [row["round"] for row in state["review_audit"]] == [1, 2, 3, 4, 5, 6]
        assert state["review_audit"][0]["trigger"] == "periodic"
        assert state["review_audit"][0]["verdict"] == "continue"
        assert state["review_audit"][0]["cost_usd"] == 0.01
        assert goal.present(state)["last_review_trigger"] == "periodic"
    finally:
        reviewer.close()


def test_review_state_summary_shows_effective_cadence_and_verdict_applied(isolated_home):
    stats = [{"round": n, "elapsed_s": 10, "decision": "discard", "input_tokens": 100,
              "model_calls": 1, "tool_calls": 1, "cost_usd": 0.01} for n in range(1, 13)]
    state = {
        "version": 2, "text": "goal", "created": 0.0, "stops": 12,
        "spec": {"success": {"metric_key": "score", "direction": "max"},
                 "review": {"every": 10}, "budget": {}},
        "review_history": [{"round": 11, "verdict": "steer", "applied": "continue"}],
        "review_audit": [], "round_stats": stats, "last_eval": {"decision": "discard"},
    }
    text = goal._state_summary(state, settings={"goal_review_every": 6})
    assert "r11:steer->continue" in text
    assert "Recent window: 6 rounds" in text
    assert "effective cadence 6 from settings" in text
    shown = goal.present(state, settings={"goal_review_every": 6}, now=10.0)
    assert shown["review_every"] == 6 and shown["review_every_source"] == "settings"


def test_review_input_labels_the_eight_ledger_entries_it_sends(isolated_home, tmp_path):
    session_dir, _, state, _ = _start(tmp_path, name="ledger")
    ledger = goal._ledger_path(session_dir)
    with ledger.open("w", encoding="utf-8") as f:
        for n in range(1, 11):
            f.write(json.dumps({"attempt": f"{n:03d}", "round": n, "decision": "discard"}) + "\n")
    text = goal._review_input(session_dir, state, {})
    assert "ledger tail (last 4 attempts)" in text
    assert '"attempt":"007"' in text and '"attempt":"010"' in text
    assert '"attempt":"006"' not in text


def test_advice_appears_only_on_the_review_round_and_is_bounded(isolated_home):
    advice = " ".join(["Act on the bottleneck."] * 200)
    state = {
        "version": 2, "text": "goal", "stops": 10, "created": 0.0,
        "spec": {"success": {"metric_key": "score", "direction": "max", "target": 3},
                 "budget": {}, "directions": ["Direction A"]},
        "baseline": {"attempt": "000", "valid": True, "metric": 1.0},
        "best": {"metric": 2.0, "round": 10},
        "last_eval": {"decision": "keep", "metric": 2.0},
        "advice": {"round": 10, "verdict": "steer", "text": advice,
                   "reminder": "Act on the bottleneck.", "expires_after_round": 12},
    }
    full = goal.continuation(state)
    assert full.startswith("Target: score max 3\nReviewer advice: ")
    assert full.endswith("\nkeep going, don't give up.")
    assert "[...]" in full.split("Reviewer advice:", 1)[1]
    state["stops"] = 11
    assert goal.continuation(state) == "Target: score max 3\nkeep going, don't give up."
    state["stops"] = 13
    assert goal.continuation(state) == "Target: score max 3\nkeep going, don't give up."


def test_unavailable_review_keeps_unexpired_advice(isolated_home, tmp_path):
    reviewer = FakeChat([
        {"content": '{"verdict":"steer","reason":"slow","advice":"Use the cache."}'},
        {"content": "not json"},
    ])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, changes={
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None}})
        assert goal.advance(session_dir)["action"] == "continue"
        assert goal.status(session_dir)["advice"]["text"] == "Use the cache."
        assert goal.advance(session_dir)["action"] == "continue"
        state = goal.status(session_dir)
        assert state["last_review"] == "unavailable"
        assert state["advice"]["round"] == 1 and state["advice"]["text"] == "Use the cache."
    finally:
        reviewer.close()


def test_review_history_records_consecutive_stalled_reviews_without_forcing_stop(isolated_home):
    state = {
        "version": 2, "text": "goal", "stops": 6,
        "spec": {"success": {"metric_key": "score", "direction": "max", "target": 3},
                 "budget": {}},
        "baseline": {"attempt": "000", "valid": True, "metric": 1.0},
        "best": {"metric": 2.0, "round": 1},
        "last_eval": {"decision": "discard", "metric": 2.0},
        "review_history": [
            {"round": 4, "verdict": "stalled", "applied": "continue", "advice": "A"},
            {"round": 6, "verdict": "stalled", "applied": "continue", "advice": "B"},
        ],
    }
    summary = goal._state_summary(state)
    assert "r4:stalled->continue" in summary and "r6:stalled->continue" in summary
    assert goal.continuation(state) == "Target: score max 3\nkeep going, don't give up."
    state["review_history"] = [{"round": 6, "verdict": "steer", "applied": "continue", "advice": "B"}]
    assert "r6:steer->continue" in goal._state_summary(state)


def test_review_evidence_packet_is_bounded_and_reports_missing_sections(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("# Guide\n\n## Research conclusions\nLocal search saturated.\n\n## Other\nNo.\n",
                                       encoding="utf-8")
    (project / "HANDOFF.md").write_text("round 1\nround 2\n" + "x" * 200, encoding="utf-8")
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    spec = _merge(_base_spec(_metric_evaluator(project)), {
        "review": {"every": None, "allow_achieved": False, "stall_rounds": None,
                   "evidence": [
                       {"path": "AGENTS.md", "section": "Research conclusions"},
                       {"path": "HANDOFF.md", "tail_chars": 40},
                       {"path": "missing.md"},
                   ]},
    })
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / "session"
    state = goal.start_spec(session_dir, spec_path, cwd=project)
    packet = goal._evidence_packet(project, state)
    assert "[E1] AGENTS.md" in packet and "Local search saturated." in packet
    assert "## Other" not in packet
    assert "[E2] HANDOFF.md" in packet and "x" * 40 in packet
    assert packet.index("[E2] HANDOFF.md") < packet.index("x" * 40) < packet.index("[E3]")
    assert "[E3] missing.md" in packet and "unavailable" in packet
    assert len(packet) < 4000
    with pytest.raises(goal.GoalError):
        goal.load_spec(_write_spec(project, _merge(_base_spec(_metric_evaluator(project)), {
            "review": {"evidence": [{"path": "../outside.md"}]}})), project)


def test_reviewer_research_block_is_parsed_and_reaches_advice(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "plateau", "advice": "Try exact synthesis.",
        "research": {"bottleneck": "local search", "direction": "global circuit synthesis",
                     "next_experiment": "exact 5-op rebuild", "stop_doing": ["more polling"],
                     "confidence": "medium", "evidence_ids": ["E1"],
                     "recommend_replan": True, "search_limited": True}})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, changes={
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None}})
        decision = goal.advance(session_dir)
        message = decision["message"]
        for part in ("Bottleneck: local search", "Direction: global circuit synthesis",
                     "Next experiment: exact 5-op rebuild", "Stop doing: more polling",
                     "recommend", "search is limited"):
            assert part in message, part
        state = goal.status(session_dir)
        assert state["review_history"][-1]["research"]["bottleneck"] == "local search"
        assert state["review_history"][-1]["research"]["confidence"] == "medium"
        assert state["review_history"][-1]["research"]["evidence_ids"] == ["E1"]
    finally:
        reviewer.close()


def test_manual_review_is_advisory_and_does_not_advance_the_round(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "check direction", "advice": "Test the global method."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, changes={
            "review": {"every": None, "allow_achieved": False, "stall_rounds": None}})
        state = goal.status(session_dir)
        assert state["stops"] == 0
        result = goal.manual_review(session_dir)
        assert result["action"] == "reviewed"
        assert "Reviewer advice: Test the global method." in result["message"]
        state = goal.status(session_dir)
        assert state["stops"] == 0 and state["reviews"] == 1
        assert state["review_audit"][-1]["trigger"] == "manual"
        assert state["advice"]["text"] == "Test the global method."
        assert len(reviewer.requests) == 1
    finally:
        reviewer.close()


def test_reviewer_receives_recent_context_and_main_agent_can_ask(isolated_home, tmp_path):
    session_dir, project, state, _ = _start(tmp_path, name="recent-ctx")
    log = session_dir / "log"
    log.mkdir(parents=True, exist_ok=True)
    with open(log / "journal.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "assistant", "text": "Examined the solver bottleneck."}) + "\n")
        f.write(json.dumps({"kind": "tool_call", "args": json.dumps(
            {"command": "python3 probe.py", "description": "Probe the solver"})}) + "\n")
        f.write(json.dumps({"kind": "tool_result", "exit_code": 0, "duration_s": 1.2,
                            "output": ""}) + "\n")
    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "need a new direction",
        "advice": "Try the global circuit method."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        text = goal._review_input(session_dir, state, {})
        assert "Recent context" in text
        assert "Examined the solver bottleneck." in text
        assert "Probe the solver" in text
        result = goal.ask_reviewer(session_dir, "What should I do next?")
        assert result["ok"] is True and "Try the global circuit method." in result["advice"]
        sent = json.dumps(reviewer.requests[0])
        assert "Main agent question:" in sent and "What should I do next?" in sent
        assert "Recent context" in sent
        state = goal.status(session_dir)
        assert state["stops"] == 0 and state["reviews"] == 1
        assert state["review_audit"][-1]["trigger"] == "ask"
    finally:
        reviewer.close()


def test_ask_advice_reaches_the_next_round_continuation(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "new mechanism",
        "advice": "Try population synthesis."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, project, _, _ = _start(tmp_path, changes={
            "review": {"every": None, "allow_achieved": False, "stall_rounds": None}})
        # Asked while round 1 runs (stops == 0): the answer guides the round after it finishes.
        assert goal.status(session_dir)["stops"] == 0
        assert goal.ask_reviewer(session_dir, "Which mechanism should I try?")["ok"] is True
        assert goal.status(session_dir)["advice"]["round"] == 1
        _set_artifact(project, "2.0")
        decision = goal.advance(session_dir)
        assert "Reviewer advice: Try population synthesis." in decision["message"]
    finally:
        reviewer.close()


def test_contract_pending_continuation_shows_validation_error(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    session_dir = tmp_path / "pending"
    state = goal.start_auto(session_dir, "raise the score", cwd=project)
    goal.write(session_dir, state)
    goal.advance(session_dir)
    state = goal.status(session_dir)
    text = goal.continuation(state)
    assert "Contract pending:" in text and "goal/spec.json" in text
    assert text.endswith("keep going, don't give up.")


def test_frozen_contract_restore_notice_appears_once(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    session_dir = tmp_path / "restore"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    goal.advance(session_dir)
    from test_goal_auto_setup import _write_contract
    _write_contract(project, objective="raise the score", target=5.0)
    goal.advance(session_dir)
    state = goal.status(session_dir)
    assert state["mode"] == "auto"
    _write_contract(project, objective="raise the score", target=9.0, scale=2.0)
    decision = goal.advance(session_dir)
    assert "frozen" in decision["message"].lower() and "goal/evaluate.py" in decision["message"]
    assert decision["message"].endswith("keep going, don't give up.")
    state = goal.status(session_dir)
    assert state["spec"]["success"]["target"] == 5.0
    next_message = goal.continuation({**state, "stops": int(state.get("stops") or 0) + 1})
    assert "cannot edit" not in next_message


def test_repeated_ask_on_same_evidence_reuses_answer(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "help", "advice": "Try method X."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, changes={
            "review": {"every": None, "allow_achieved": False, "stall_rounds": None}})
        first = goal.ask_reviewer(session_dir, "What next?")
        second = goal.ask_reviewer(session_dir, "  What   next? ")
        assert first["ok"] and second["ok"]
        assert first["advice"] == second["advice"] == "Try method X."
        assert second.get("cached") is True
        assert len(reviewer.requests) == 1
    finally:
        reviewer.close()


def test_goal_ask_cli_returns_reviewer_advice_without_advancing_round(isolated_home, tmp_path, capsys, monkeypatch):
    from freehand import cli

    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "helpful", "advice": "Try the second method."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, changes={
            "review": {"every": None, "allow_achieved": False, "stall_rounds": None}})
        monkeypatch.setenv("FREEHAND_SESSION", str(session_dir))
        rc = cli.main(["goal", "ask", "Which direction should I try?"])
        out = capsys.readouterr().out
        assert rc == 0 and "Try the second method." in out
        state = goal.status(session_dir)
        assert state["stops"] == 0 and state["reviews"] == 1
        assert state["review_audit"][-1]["trigger"] == "ask"
        assert "Main agent question:" in json.dumps(reviewer.requests[0])
    finally:
        reviewer.close()


def test_reviewer_contract_patch_can_update_evaluator_files(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "goal").mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    eval_path = project / "goal" / "evaluate.py"
    eval_path.write_text(
        "import json, os\nfrom pathlib import Path\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n",
        encoding="utf-8")
    spec = _merge(_base_spec(f'"{sys.executable}" "{eval_path}"'), {
        "success": {"frozen_files": ["goal/evaluate.py"]},
    })
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / "session"
    state = goal.start_spec(session_dir, spec_path, cwd=project)
    new_code = ("import json, os\nfrom pathlib import Path\n"
                "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text()) * 2}))\n")
    changed, error = goal._apply_contract_patch(session_dir, state, project, {
        "target": 8.0,
        "files": [{"path": "goal/evaluate.py", "content": new_code}],
    })
    assert changed is True and error is None
    assert eval_path.read_text(encoding="utf-8") == new_code
    assert state["spec"]["success"]["target"] == 8.0
    assert state["frozen"]["goal/evaluate.py"] == goal._sha256_file(eval_path)


def test_invalid_reviewer_contract_patch_is_rejected_without_changing_contract(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "bad patch", "advice": "advice",
        "contract": {"unknown_field": 1}})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, changes={
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None}})
        before = goal.status(session_dir)["spec_hash"]
        decision = goal.advance(session_dir)
        assert decision["action"] == "continue"
        assert goal.status(session_dir)["spec_hash"] == before
        assert "invalid response" in decision.get("detail", "")
    finally:
        reviewer.close()


def test_reviewer_history_reports_latest_two_reviews_and_verified_delta(isolated_home, tmp_path):
    session_dir, _, state, _ = _start(tmp_path, name="history")
    state["review_history"] = [
        {"round": 1, "verdict": "steer", "applied": "continue", "advice": "Old advice."},
        {"round": 2, "verdict": "steer", "applied": "continue", "advice": "Second advice."},
        {"round": 3, "verdict": "stalled", "applied": "continue", "advice": "Latest advice."},
    ]
    records = [
        {"round": 1, "metric": 5.0}, {"round": 2, "metric": 4.0},
        {"round": 3, "metric": 4.0}, {"round": 4, "metric": 3.5},
    ]
    text = goal._review_history_text(state, records)
    assert "Old advice" not in text
    assert "r2: verdict steer, applied continue" in text
    assert "Second advice." in text
    assert "verified metric 4 (r2) -> 3.5 (r4), delta -0.5" in text
    assert "attribution unknown" in text
    assert "r3: verdict stalled" in text
    assert "Latest advice." in text
    ledger = goal._ledger_path(session_dir)
    with ledger.open("w", encoding="utf-8") as f:
        for row in records:
            f.write(json.dumps({"attempt": f"{row['round']:03d}", "round": row["round"],
                                "decision": "keep", "valid": True, "metric": row["metric"]}) + "\n")
    sent = goal._review_input(session_dir, state, {})
    assert "Recent reviews (latest two" in sent
    assert "Latest advice." in sent and "verified metric 4 (r2) -> 3.5 (r4)" in sent


def test_reviewer_every_three_steers_with_rich_state_even_on_continue(isolated_home, tmp_path):
    rich = {
        "verdict": "continue",
        "reason": "still below target",
        "advice": "Try a stronger model family.",
        "opinion": "Current features may be too weak.",
        "suggestions": ["Read competition discussions", "Add embedding features"],
        "file_state": "artifact.txt unchanged at 1.0",
        "research_state": "best 1.0 after 3 tries",
    }
    reviewer = FakeChat([{"content": json.dumps(rich)}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, project, _, _ = _start(tmp_path, artifact="1.0", changes={
            "success": {"target": 2.0},
            "review": {"every": 3, "allow_achieved": False, "stall_rounds": None},
        })
        decisions = [goal.advance(session_dir) for _ in range(3)]
        assert len(reviewer.requests) == 1
        third = decisions[-1]
        assert third["action"] == "continue"
        state = goal.status(session_dir)
        assert state["reviews"] == 1 and state["last_review"] == "continue"
        assert state["last_review_round"] == 3
        assert "Try a stronger model family." in state["advice"]["text"]
        message = third["message"]
        for part in ("Reviewer advice: Try a stronger model family.",
                     "Opinion: Current features may be too weak.",
                     "Idea: Read competition discussions",
                     "Idea: Add embedding features"):
            assert part in message
        next_decision = goal.advance(session_dir)
        assert "Reviewer advice" not in next_decision["message"]
        assert len(reviewer.requests) == 1
    finally:
        reviewer.close()


def test_reviewer_v2_achieved_override_malformed_unavailable_and_stall_trigger(isolated_home, tmp_path):
    # allow_achieved false: reviewer says achieved, it is overridden because the target is unmet.
    reviewer = FakeChat([
        {"content": '{"verdict":"achieved","reason":"looks done","advice":""}'},
        {"content": "not json at all"},
        {"content": '{"verdict":"bogus","reason":"x","advice":""}'},
    ])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, project, _, _ = _start(tmp_path, artifact="1.0", name="override", changes={
            "success": {"target": 5.0},
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None},
        })
        result = goal.advance(session_dir)
        assert result["action"] == "continue" and "overridden" in result.get("detail", "")
        state = goal.status(session_dir)
        assert state["achieved"] is False and state["active"] is True
        entry = state["review_history"][-1]
        assert entry["verdict"] == "achieved" and entry["override"] == "achieved"
        assert entry["applied"] == "continue" and state["last_review"] == "continue"

        # Malformed reviewer output counts a failure and keeps the deterministic loop running.
        second = goal.advance(session_dir)
        assert second["action"] == "continue" and "invalid response" in second.get("detail", "")
        state = goal.status(session_dir)
        assert state["reviewer_failures"] == 1 and state["active"] is True
        third = goal.advance(session_dir)
        assert third["action"] == "continue" and state["reviewer_failures"] == 1
        assert goal.status(session_dir)["reviewer_failures"] == 2
        assert len(reviewer.requests) == 3
    finally:
        reviewer.close()

    # allow_achieved true with no target: reviewer achieved is honored.
    reviewer2 = FakeChat([{"content": '{"verdict":"achieved","reason":"done","advice":""}'}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer2.url,
                                               "model": "reviewer-model", "auth": "none"})
        session2, _, _, _ = _start(tmp_path, artifact="1.0", name="allow", changes={
            "review": {"every": 1, "allow_achieved": True, "stall_rounds": None},
        })
        result = goal.advance(session2)
        assert result["action"] == "achieved"
        state = goal.status(session2)
        assert state["achieved"] is True and state["achieved_by"] == "reviewer"
        assert state["active"] is False
    finally:
        reviewer2.close()

    # allow_achieved true but target unmet: still overridden.
    reviewer3 = FakeChat([{"content": '{"verdict":"achieved","reason":"done","advice":""}'}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer3.url,
                                               "model": "reviewer-model", "auth": "none"})
        session3, _, _, _ = _start(tmp_path, artifact="1.0", name="unmet", changes={
            "success": {"target": 5.0},
            "review": {"every": 1, "allow_achieved": True, "stall_rounds": None},
        })
        result = goal.advance(session3)
        assert result["action"] == "continue" and "deterministic target" in result.get("detail", "")
        assert goal.status(session3)["achieved"] is False
    finally:
        reviewer3.close()

    # No reviewer configured: failure is counted, warning shown, loop continues.
    session.write_settings({})
    session4, _, _, _ = _start(tmp_path, artifact="1.0", name="unavailable", changes={
        "review": {"every": 1, "allow_achieved": False, "stall_rounds": None},
    })
    result = goal.advance(session4)
    assert result["action"] == "continue" and "Goal mode is off" in result.get("detail", "")
    state = goal.status(session4)
    assert state["reviewer_failures"] == 1 and state["active"] is True
    assert state["reviewer_cost_usd"] == 0.0

    # stall_rounds triggers a review even when the periodic every is disabled.
    reviewer4 = FakeChat([{"content": '{"verdict":"steer","reason":"stuck","advice":"try B"}'}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer4.url,
                                               "model": "reviewer-model", "auth": "none"})
        session5, _, _, _ = _start(tmp_path, artifact="1.0", name="stalltrigger", changes={
            "review": {"every": None, "allow_achieved": False, "stall_rounds": 2},
        })
        goal.advance(session5)
        assert len(reviewer4.requests) == 0
        second = goal.advance(session5)
        assert "try B" in second["message"] and len(reviewer4.requests) == 1
        state = goal.status(session5)
        assert state["last_review_round"] == 2 and state["last_review"] == "steer"
    finally:
        reviewer4.close()

    # stalled under pause policy pauses the goal.
    reviewer5 = FakeChat([{"content": '{"verdict":"stalled","reason":"no progress","advice":"x"}'}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer5.url,
                                               "model": "reviewer-model", "auth": "none"})
        session6, _, _, _ = _start(tmp_path, artifact="1.0", name="stallpause", changes={
            "budget": {"on_no_progress": "pause"},
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None},
        })
        result = goal.advance(session6)
        assert result["action"] == "paused"
        state = goal.status(session6)
        assert state["paused_reason"].startswith("stalled:") and state["active"] is False
    finally:
        reviewer5.close()


def test_lifecycle_pause_resume_done_final_off_and_ledger_continuation(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="1.0",
                                        changes={"success": {"target": 10.0},
                                                 "budget": {"max_rounds": 10}})
    _set_artifact(project, "2.0")
    goal.advance(session_dir)
    assert goal.status(session_dir)["stops"] == 1

    paused = goal.pause(session_dir)
    assert paused["active"] is False and paused["paused_reason"] == "user_paused"
    assert goal.advance(session_dir)["action"] == "none"
    assert goal.pause(tmp_path / "missing") is None

    resumed = goal.resume(session_dir)
    assert resumed["active"] is True and resumed["paused_reason"] is None
    assert resumed["stops"] == 1 and resumed["best"]["metric"] == 2.0
    _set_artifact(project, "3.0")
    goal.advance(session_dir)
    state = goal.status(session_dir)
    assert state["stops"] == 2 and state["best"]["metric"] == 3.0 and state["best"]["round"] == 2
    records = _records(session_dir)
    assert [r["attempt"] for r in records] == ["000", "001", "002"]
    assert records[2]["parent"] == 1 and records[2]["duplicate_of"] is None

    done = goal.mark_done(session_dir)
    assert done["achieved"] is True and done["achieved_by"] == "human" and done["active"] is False
    assert goal.mark_done(tmp_path / "missing") is None
    resumed_done = goal.resume(session_dir)
    assert resumed_done["active"] is False and resumed_done["achieved"] is True

    off_dir, _, _, _ = _start(tmp_path, artifact="1.0", name="off")
    goal.stop(off_dir)
    assert goal.status(off_dir) is None
    assert goal.resume(off_dir) is None

    # mark_done runs the final gate when present.
    project2 = tmp_path / "done-final"
    project2.mkdir()
    (project2 / "artifact.txt").write_text("1.0", encoding="utf-8")
    eval2 = _metric_evaluator(project2)
    final_eval = _write_script(project2, "final.py", "import json\nprint(json.dumps({'score': 2.0}))\n")
    spec = _merge(_base_spec(eval2), {
        "final": {"evaluate": final_eval, "metric_key": "score", "direction": "max",
                  "target": 2.0, "timeout_s": 5},
    })
    spec_path = _write_spec(project2, spec, "spec2.json")
    session2 = tmp_path / "done-session"
    goal.start_spec(session2, spec_path, cwd=project2)
    done2 = goal.mark_done(session2)
    assert done2["achieved"] is True and done2["achieved_by"] == "final"
    assert (session2 / ".state" / "goal" / "final.json").exists()

    # mark_done with a failing final records final_failed.
    project3 = tmp_path / "done-fail"
    project3.mkdir()
    (project3 / "artifact.txt").write_text("1.0", encoding="utf-8")
    eval3 = _metric_evaluator(project3)
    final_bad = _write_script(project3, "final.py", "import sys\nsys.exit(4)\n")
    spec3 = _merge(_base_spec(eval3), {
        "final": {"evaluate": final_bad, "metric_key": "score", "direction": "max", "timeout_s": 5},
    })
    spec3_path = _write_spec(project3, spec3, "spec3.json")
    session3 = tmp_path / "done-fail-session"
    goal.start_spec(session3, spec3_path, cwd=project3)
    done3 = goal.mark_done(session3)
    assert done3["achieved"] is False and done3["stopped_reason"] == "final_failed"

    # /goal final: error when absent, continue when valid but under target, stopped when invalid.
    no_final_dir, _, _, _ = _start(tmp_path, artifact="1.0", name="nofinal")
    assert goal.run_final(no_final_dir)["action"] == "error"
    assert goal.run_final(off_dir)["action"] == "error"

    project4 = tmp_path / "run-final"
    project4.mkdir()
    (project4 / "artifact.txt").write_text("1.0", encoding="utf-8")
    eval4 = _metric_evaluator(project4)
    final4 = _write_script(project4, "final.py", "import json\nprint(json.dumps({'score': 4.0}))\n")
    spec4 = _merge(_base_spec(eval4), {
        "final": {"evaluate": final4, "metric_key": "score", "direction": "max",
                  "target": 5.0, "timeout_s": 5},
    })
    path4 = _write_spec(project4, spec4, "spec4.json")
    session4 = tmp_path / "run-final-session"
    goal.start_spec(session4, path4, cwd=project4)
    result = goal.run_final(session4)
    assert result["action"] == "continue" and result["final"]["metric"] == 4.0
    state4 = goal.status(session4)
    assert state4["active"] is True and state4["achieved"] is False
    assert goal.run_final(session4)["action"] == "error"

    project5 = tmp_path / "run-final-bad"
    project5.mkdir()
    (project5 / "artifact.txt").write_text("1.0", encoding="utf-8")
    eval5 = _metric_evaluator(project5)
    final5 = _write_script(project5, "final.py", "import sys\nsys.exit(5)\n")
    spec5 = _merge(_base_spec(eval5), {
        "final": {"evaluate": final5, "metric_key": "score", "direction": "max", "timeout_s": 5},
    })
    path5 = _write_spec(project5, spec5, "spec5.json")
    session5 = tmp_path / "run-final-bad-session"
    goal.start_spec(session5, path5, cwd=project5)
    result = goal.run_final(session5)
    assert result["action"] == "stopped"
    state5 = goal.status(session5)
    assert state5["stopped_reason"] == "final_failed" and state5["active"] is False


def test_budget_counts_reviewer_cost(isolated_home, tmp_path):
    reviewer = FakeChat([
        {"content": '{"verdict":"continue","reason":"ok","advice":""}'},
        {"content": '{"verdict":"continue","reason":"ok","advice":""}'},
    ], usage={"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.25})
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, project, _, _ = _start(tmp_path, artifact="1.0", name="revcost", changes={
            "budget": {"max_cost_usd": 0.5},
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None},
        })
        assert goal.advance(session_dir, cost_usd=0.1)["action"] == "continue"
        assert goal.status(session_dir)["reviewer_cost_usd"] == 0.25
        assert goal.advance(session_dir, cost_usd=0.1)["action"] == "continue"
        assert goal.status(session_dir)["reviewer_cost_usd"] == 0.5
        stopped = goal.advance(session_dir, cost_usd=0.1)
        assert stopped["action"] == "stopped"
        state = goal.status(session_dir)
        assert state["stopped_reason"] == "max_cost_usd"
        assert goal.present(state, cost_usd=0.1)["cost_usd"] == 0.6
    finally:
        reviewer.close()


def test_terminal_goal_spec_end_to_end_baseline_rounds_target_and_invalid_spec(isolated_home, tmp_path):
    import io
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

    project = tmp_path / "project"
    project.mkdir()
    artifact = project / "artifact.txt"
    artifact.write_text("1.0", encoding="utf-8")
    counter = project / "eval_count.txt"
    evaluator = _write_script(project, "eval.py", (
        "import json, os\nfrom pathlib import Path\n"
        "c = Path(__file__).with_name('eval_count.txt')\n"
        "n = int(c.read_text()) if c.exists() else 0\n"
        "c.write_text(str(n + 1))\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n"
    ))
    spec = _merge(_base_spec(evaluator), {"objective": "reach five", "success": {"target": 5.0},
                                          "budget": {"max_rounds": 5}})
    _write_auto_spec(project, spec)

    def reply(value: str, text: str):
        def respond(body):
            artifact.write_text(value, encoding="utf-8")
            return [say(text)]
        return respond

    main = FakeResponses([reply("2.0", "round one"), reply("5.0", "round two")])
    try:
        session.save_setting("api_base", main.url)
        d = session.create(project, interactive=True)
        console = Console(file=io.StringIO(), width=120)
        app = ui.Interactive(d, project, pt_output=DummyOutput(), console=console)
        assert app.handle("/goal --auto reach five") is None
        wait_until(lambda: (goal.status(d) or {}).get("achieved") is True and not app.busy,
                   what="terminal auto goal achieved")
        state = goal.status(d)
        assert state["achieved_by"] == "check" and state["best"]["metric"] == 5.0
        assert state["stops"] == 2 and int(counter.read_text()) == 3
        assert len(main.requests) == 2
        users = [i["content"][0]["text"] for i in json.loads((d / "transcript.json").read_text())["items"]
                 if i.get("role") == "user"]
        assert users[0].endswith("Goal: reach five")
        assert "goal/spec.json" not in users[0]
        assert any("Target:" in user for user in users)
        journal_lines = (d / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()
        events = list(map(json.loads, journal_lines))
        journal_users = [e.get("text", "") for e in events if e.get("kind") == "user"]
        assert any(row.endswith("Goal: reach five") for row in journal_users)
        assert not any(e.get("kind") == "goal_context_reset" for e in events)
        assert len(_ledger(d)) == 3
        before = len(main.requests)
        app.handle("/goal --spec missing.json")
        assert len(main.requests) == before
        assert "no longer supported" in console.file.getvalue()
        assert goal.status(d)["achieved"] is True
    finally:
        main.close()


def test_terminal_goal_pause_resume_off_lifecycle(isolated_home, tmp_path):
    import io
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

    project = tmp_path / "project"
    project.mkdir()
    artifact = project / "artifact.txt"
    artifact.write_text("1.0", encoding="utf-8")
    evaluator = _metric_evaluator(project)
    spec = _merge(_base_spec(evaluator), {
        "objective": "iterate", "budget": {"max_rounds": 2},
        "review": {"every": None, "allow_achieved": False, "stall_rounds": None},
    })
    _write_auto_spec(project, spec)
    main = FakeResponses([[say(f"step {i}")] for i in range(10)])
    try:
        session.save_setting("api_base", main.url)
        d = session.create(project, interactive=True)
        app = ui.Interactive(d, project, pt_output=DummyOutput(),
                             console=Console(file=io.StringIO(), width=120))
        assert app.handle("/goal --auto iterate") is None
        wait_until(lambda: (goal.status(d) or {}).get("stopped_reason") == "max_rounds" and not app.busy,
                   what="terminal auto goal stops at max rounds")
        state = goal.status(d)
        assert state["stops"] == 2 and state["active"] is False

        assert app.handle("/goal pause") is None
        assert goal.status(d)["paused_reason"] == "user_paused"
        assert goal.status(d)["active"] is False

        assert app.handle("/goal resume") is None
        wait_until(lambda: (goal.status(d) or {}).get("stopped_reason") == "max_rounds"
                   and (goal.status(d) or {}).get("stops") == 3 and not app.busy,
                   what="terminal resumed goal runs another round")
        users = [i["content"][0]["text"] for i in json.loads((d / "transcript.json").read_text())["items"]
                 if i.get("role") == "user"]
        assert "Target:" in users[-1] and "keep going, don't give up." in users[-1]

        assert app.handle("/goal off") is None
        assert goal.status(d) is None
        assert "Goal cleared" in app.c.file.getvalue()
    finally:
        main.close()


def test_web_goal_spec_end_to_end_target_pause_resume_off(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    artifact = project / "artifact.txt"
    artifact.write_text("1.0", encoding="utf-8")
    counter = project / "eval_count.txt"
    evaluator = _write_script(project, "eval.py", (
        "import json, os\nfrom pathlib import Path\n"
        "c = Path(__file__).with_name('eval_count.txt')\n"
        "n = int(c.read_text()) if c.exists() else 0\n"
        "c.write_text(str(n + 1))\n"
        "print(json.dumps({'score': float(Path(os.environ['GOAL_ARTIFACT']).read_text())}))\n"
    ))
    _write_auto_spec(project, _merge(_base_spec(evaluator), {
        "objective": "reach five", "success": {"target": 5.0}, "budget": {"max_rounds": 5},
    }))
    _write_spec(project, _merge(_base_spec(evaluator), {
        "objective": "keep iterating", "success": {"target": 99.0},
        "budget": {"max_rounds": 100},
        "review": {"every": None, "allow_achieved": False, "stall_rounds": None},
    }), "loop-spec.json")

    def reply(value: str, text: str):
        def respond(body):
            artifact.write_text(value, encoding="utf-8")
            return [say(text)]
        return respond

    main = FakeResponses([reply("2.0", "round one"), reply("5.0", "round two")]
                         + [[say(f"step {i}")] for i in range(100)])
    client = Client(project)
    try:
        session.set_trust(client.hub.cwd, True)
        session.save_setting("api_base", main.url)
        sid = client.request("/api/sessions", {})[1]["id"]
        at = f"/api/sessions/{sid}"
        status, result = client.request(at + "/goal", {"text": "--auto reach five"})
        assert status == 200 and result["result"] == "started"
        wait_until(lambda: (client.request(at)[1]["state"]["goal"] or {}).get("achieved") is True,
                   what="web spec goal achieved")
        state = client.request(at)[1]["state"]
        assert state["goal"]["achieved_by"] == "check" and state["goal"]["rounds"] == 2
        assert state["goal"]["best_metric"] == 5.0 and state["goal"]["last_metric"] == 5.0
        web_dir = client.hub.controller(sid).dir
        web_events = [json.loads(line) for line in
                      (web_dir / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
        assert not any(e.get("kind") == "goal_context_reset" for e in web_events)
        assert int(counter.read_text()) == 3 and len(main.requests) == 2
        history = json.dumps(client.request(at)[1]["history"])
        assert "Target:" in history and "keep going, don't give up." in history
        # Invalid specs fail cleanly before any model call.
        before = len(main.requests)
        status, error = client.request(at + "/goal", {"text": "--spec missing.json"})
        assert status == 409 and "no longer supported" in error["error"]
        assert len(main.requests) == before

        # A second session exercises pause, resume via steer, and off.
        sid2 = client.request("/api/sessions", {})[1]["id"]
        at2 = f"/api/sessions/{sid2}"
        _write_auto_spec(project, _merge(_base_spec(evaluator), {
            "objective": "keep iterating", "success": {"target": 99.0},
            "budget": {"max_rounds": 100},
            "review": {"every": None, "allow_achieved": False, "stall_rounds": None},
        }))
        status, result = client.request(at2 + "/goal", {"text": "--auto keep iterating"})
        assert status == 200 and result["result"] == "started"
        wait_until(lambda: (client.request(at2)[1]["state"]["goal"] or {}).get("rounds", 0) >= 1,
                   what="second spec goal runs a round")
        status, paused = client.request(at2 + "/goal", {"text": "pause"})
        assert status == 200 and paused["message"] == "Goal paused."
        wait_until(lambda: not client.request(at2)[1]["state"]["busy"], what="paused goal turn ends")
        goal_state = client.request(at2)[1]["state"]["goal"]
        assert goal_state["active"] is False and goal_state["paused_reason"] == "user_paused"
        paused_rounds = goal_state["rounds"]
        status, resumed = client.request(at2 + "/goal", {"text": "resume"})
        assert status == 200 and resumed["message"] == "Goal resumed."
        wait_until(lambda: (client.request(at2)[1]["state"]["goal"] or {}).get("rounds", 0) > paused_rounds,
                   what="resumed goal continues from the ledger")
        status, cleared = client.request(at2 + "/goal", {"text": "off"})
        assert status == 200 and cleared["goal"] is None
        wait_until(lambda: not client.request(at2)[1]["state"]["busy"], what="cleared goal turn ends")
        assert client.request(at2)[1]["state"]["goal"] is None
    finally:
        main.close()
        client.close()


def test_interrupt_or_send_failure_pauses_spec_goal_instead_of_clearing(isolated_home, tmp_path):
    import io
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

    for stopping, reason in ((True, "interrupted"), (False, "turn_failed")):
        sub = tmp_path / ("stop" if stopping else "fail")
        sub.mkdir()
        project = sub / "project"
        project.mkdir()
        (project / "artifact.txt").write_text("1.0", encoding="utf-8")
        evaluator = _metric_evaluator(project)
        spec = _merge(_base_spec(evaluator), {"budget": {"max_rounds": 5}})
        _write_auto_spec(project, spec)
        session.save_setting("api_base", "http://127.0.0.1:9/v1")
        d = session.create(project, interactive=True)
        app = ui.Interactive(d, project, pt_output=DummyOutput(),
                             console=Console(file=io.StringIO(), width=120))

        def fail_send(text, images=None, stop=stopping):
            if stop:
                app.stopping = True
            return False

        app.send = fail_send
        assert app.handle("/goal --auto raise the score") is None
        wait_until(lambda: (goal.status(d) or {}).get("paused_reason") == reason and not app.busy,
                   what=f"goal paused with reason {reason}")
        state = goal.status(d)
        assert state is not None and state["active"] is False and state["paused_reason"] == reason
        assert "Goal paused" in app.c.file.getvalue()


def test_artifact_placeholder_is_substituted_with_quoted_absolute_path(isolated_home, tmp_path):
    import os

    project = tmp_path / ("project with space" if os.name != "nt" else "project")
    project.mkdir()
    artifact = project / "artifact.txt"
    artifact.write_text("3.0", encoding="utf-8")
    eval_path = project / "arg_eval.py"
    eval_path.write_text((
        "import json, sys\nfrom pathlib import Path\n"
        "p = Path(sys.argv[1])\n"
        "assert p.is_absolute() and p.is_file()\n"
        "print(json.dumps({'score': float(p.read_text())}))\n"
    ), encoding="utf-8")
    validator_path = project / "arg_validator.py"
    validator_path.write_text((
        "import sys\nfrom pathlib import Path\n"
        "p = Path(sys.argv[1])\n"
        "assert p.is_absolute() and p.is_file()\n"
    ), encoding="utf-8")
    final_path = project / "arg_final.py"
    final_path.write_text((
        "import json, sys\nfrom pathlib import Path\n"
        "print(json.dumps({'score': float(Path(sys.argv[1]).read_text())}))\n"
    ), encoding="utf-8")
    spec = _merge(_base_spec(f'"{sys.executable}" "{eval_path}" {{artifact}}'), {
        "success": {
            "validator": f'"{sys.executable}" "{validator_path}" {{artifact}}',
            "target": 2.0,
        },
        "final": {
            "evaluate": f'"{sys.executable}" "{final_path}" {{artifact}}',
            "metric_key": "score", "direction": "max", "target": 2.5, "timeout_s": 10,
        },
    })
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / "session"
    state = goal.start_spec(session_dir, spec_path, cwd=project)
    assert state["baseline"]["valid"] is True and state["baseline"]["metric"] == 3.0
    record = _records(session_dir)[0]
    assert record["validator"]["exit_code"] == 0
    assert record["evaluation"]["mean"] == 3.0
    result = goal.advance(session_dir)
    assert result["action"] == "achieved"
    state = goal.status(session_dir)
    assert state["achieved_by"] == "final" and state["final"]["metric"] == 3.0
    assert goal.continuation(state)


def test_spec_validation_autonomy_and_versioning_blocks(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    evaluate = _metric_evaluator(project)
    base = _base_spec(evaluate)

    def load(changes):
        spec = _merge(base, changes)
        path = _write_spec(project, spec, "av-spec.json")
        return goal.load_spec(path, project)

    loaded = load({})
    assert loaded["autonomy"] == {"until_achieved": False, "needs_human_pauses": True,
                                  "ignore_budgets": False}
    assert loaded["versioning"] == {"git": True, "branch_prefix": "goal/", "push": False}
    only_until = load({"autonomy": {"until_achieved": True}, "versioning": {"extra": 1}})
    assert only_until["autonomy"] == {"until_achieved": True, "needs_human_pauses": False,
                                      "ignore_budgets": True}
    assert only_until["versioning"] == {"git": True, "branch_prefix": "goal/", "push": False}
    assert load({"autonomy": {"until_achieved": True, "needs_human_pauses": None}})["autonomy"] == {
        "until_achieved": True, "needs_human_pauses": False, "ignore_budgets": True}
    assert load({"autonomy": {"until_achieved": True, "needs_human_pauses": True}})["autonomy"] == {
        "until_achieved": True, "needs_human_pauses": True, "ignore_budgets": True}
    assert load({"autonomy": {"until_achieved": False, "needs_human_pauses": False}})["autonomy"] == {
        "until_achieved": False, "needs_human_pauses": False, "ignore_budgets": False}
    assert load({"autonomy": {"until_achieved": True, "ignore_budgets": False}})["autonomy"] == {
        "until_achieved": True, "needs_human_pauses": False, "ignore_budgets": False}
    assert load({"autonomy": {"until_achieved": False, "ignore_budgets": True}})["autonomy"] == {
        "until_achieved": False, "needs_human_pauses": True, "ignore_budgets": True}
    assert load({"autonomy": {"until_achieved": False, "ignore_budgets": None}})["autonomy"] == {
        "until_achieved": False, "needs_human_pauses": True, "ignore_budgets": False}
    overridden = load({"versioning": {"git": False, "branch_prefix": "feat/goal-", "push": False}})
    assert overridden["versioning"] == {"git": False, "branch_prefix": "feat/goal-", "push": False}

    for bad in ({"autonomy": "yes"}, {"autonomy": []}, {"autonomy": {"until_achieved": "yes"}},
                {"autonomy": {"until_achieved": 1}}, {"autonomy": {"needs_human_pauses": "no"}},
                {"autonomy": {"needs_human_pauses": 0}}, {"autonomy": {"ignore_budgets": "yes"}},
                {"autonomy": {"ignore_budgets": 1}}, {"versioning": "yes"},
                {"versioning": []}, {"versioning": {"git": "yes"}},
                {"versioning": {"push": "yes"}}, {"versioning": {"push": True}},
                {"versioning": {"branch_prefix": ""}}, {"versioning": {"branch_prefix": 3}},
                {"versioning": {"branch_prefix": "../x"}}, {"versioning": {"branch_prefix": "/x"}},
                {"versioning": {"branch_prefix": "x/"}}, {"versioning": {"branch_prefix": "a//b"}},
                {"versioning": {"branch_prefix": "-x"}},
                {"versioning": {"branch_prefix": "goal branch/"}}):
        with pytest.raises(goal.GoalError):
            load(bad)
    with pytest.raises(goal.GoalError) as caught:
        load({"versioning": {"push": True}})
    assert "versioning.push must be false" in str(caught.value)


def test_session_autonomy_until_achieved_softens_progress_pauses_only(isolated_home, tmp_path):
    for policy in ("pause", "stop"):
        name = "auto-npr-" + policy
        session_dir, project, _, _ = _start(tmp_path, artifact="1.0", name=name, changes={
            "budget": {"max_no_progress_rounds": 2, "on_no_progress": policy},
            "review": {"every": None},
            "autonomy": {"until_achieved": True},
        })
        _set_artifact(project, "1.0")
        assert goal.advance(session_dir)["action"] == "continue"
        second = goal.advance(session_dir)
        assert second["action"] == "continue"
        assert "No progress" in second.get("detail", "")
        state = goal.status(session_dir)
        assert state["active"] is True and state["no_progress_rounds"] == 2
        assert state["paused_reason"] is None and state["stopped_reason"] is None

    cost_dir, cost_project, _, _ = _start(tmp_path, artifact="1.0", name="auto-cost", changes={
        "budget": {"max_cost_usd": 2.0},
        "autonomy": {"until_achieved": True, "ignore_budgets": False},
    })
    _set_artifact(cost_project, "2.0")
    assert goal.advance(cost_dir, cost_usd=2.5)["action"] == "stopped"
    assert goal.status(cost_dir)["stopped_reason"] == "max_cost_usd"

    deadline_dir, deadline_project, _, _ = _start(tmp_path, artifact="1.0", name="auto-deadline",
                                                   changes={
        "budget": {"deadline": time.time() - 5},
        "autonomy": {"until_achieved": True, "ignore_budgets": False},
    })
    _set_artifact(deadline_project, "2.0")
    assert goal.advance(deadline_dir)["action"] == "stopped"
    assert goal.status(deadline_dir)["stopped_reason"] == "deadline"


def test_session_autonomy_until_achieved_reviewer_needs_human_and_stalled(isolated_home, tmp_path):
    reviewer = FakeChat([
        {"content": '{"verdict":"needs_human","reason":"need an API key","advice":"ask for key"}'},
    ])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, artifact="1.0", name="auto-human", changes={
            "review": {"every": 2, "allow_achieved": False, "stall_rounds": None},
            "autonomy": {"until_achieved": True},
        })
        first = goal.advance(session_dir)
        assert first["action"] == "continue" and len(reviewer.requests) == 0
        second = goal.advance(session_dir)
        assert second["action"] == "continue"
        assert "continuing autonomously" in second.get("detail", "")
        assert "Reviewer advice: ask for key" in second["message"]
        state = goal.status(session_dir)
        assert state["active"] is True and state["last_review"] == "needs_human"
        assert state["advice"]["round"] == 2 and state["advice"]["text"] == "ask for key"
        assert state["review_history"][-1]["applied"] == "continue"
        assert state["paused_reason"] is None
        third = goal.advance(session_dir)
        assert third["action"] == "continue"
        assert third["message"] == "Target: not set\nkeep going, don't give up."
        assert len(reviewer.requests) == 1
    finally:
        reviewer.close()

    reviewer2 = FakeChat([
        {"content": '{"verdict":"stalled","reason":"no movement","advice":"change approach"}'},
    ])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer2.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir2, _, _, _ = _start(tmp_path, artifact="1.0", name="auto-stalled", changes={
            "budget": {"on_no_progress": "pause"},
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None},
            "autonomy": {"until_achieved": True},
        })
        result = goal.advance(session_dir2)
        assert result["action"] == "continue"
        assert "stall" in result.get("detail", "").lower()
        state = goal.status(session_dir2)
        assert state["active"] is True and state["last_review"] == "stalled"
        assert state["advice"]["round"] == 1 and state["advice"]["text"] == "change approach"
        assert state["review_history"][-1]["applied"] == "continue"
        assert state["paused_reason"] is None
    finally:
        reviewer2.close()

    reviewer3 = FakeChat([
        {"content": '{"verdict":"needs_human","reason":"need approval","advice":""}'},
    ])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer3.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir3, _, _, _ = _start(tmp_path, artifact="1.0", name="auto-human-pause", changes={
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None},
            "autonomy": {"until_achieved": True, "needs_human_pauses": True},
        })
        result = goal.advance(session_dir3)
        assert result["action"] == "paused"
        state = goal.status(session_dir3)
        assert state["active"] is False and state["paused_reason"].startswith("needs_human:")
    finally:
        reviewer3.close()


def test_rules_are_normalized_snapshotted_and_shown_in_every_spec_message(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    evaluate = _metric_evaluator(project)
    base = _base_spec(evaluate)
    spec = _merge(base, {
        "rules": ["Keep experiments in the workspace.", "Be concise."],
        "review": {"every": None},
        "budget": {},
    })
    spec_path = _write_spec(project, spec)
    session_dir = tmp_path / "session"
    state = goal.start_spec(session_dir, spec_path, cwd=project)
    assert state["spec"]["rules"] == [
        "Keep experiments in the workspace.", "Be concise.", goal.DEFAULT_RULE]
    initial = goal.initial_message(state["text"], state)
    assert "Rules:\n- Keep experiments in the workspace.\n- Be concise.\n- " + goal.DEFAULT_RULE in initial
    state["advice"] = {"round": 0, "text": "Keep the contract."}
    cont = goal.continuation(state)
    assert cont == "Target: not set\nReviewer advice: Keep the contract.\nkeep going, don't give up."
    assert "Rules" not in cont
    assert "Rules: Keep experiments in the workspace. | Be concise. | " + goal.DEFAULT_RULE in \
        goal._state_summary(state)
    assert "Rules: Keep experiments in the workspace. | Be concise. | " + goal.DEFAULT_RULE in \
        goal._runner_state_summary(state, {})
    report = goal.report(session_dir)
    assert "- **Rules:** Keep experiments in the workspace.; Be concise.; " + goal.DEFAULT_RULE in report

    # A custom rules change is part of the spec snapshot and its hash.
    changed = _merge(base, {"rules": ["Keep experiments in the workspace."]})
    changed_state = goal.start_spec(tmp_path / "session2", _write_spec(project, changed, "s2.json"),
                                    cwd=project)
    assert changed_state["spec_hash"] != state["spec_hash"]
    assert changed_state["spec"]["rules"] == ["Keep experiments in the workspace.", goal.DEFAULT_RULE]


def test_ignore_budgets_defaults_to_until_achieved_and_skips_spec_budgets(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="1.0", name="ignored", changes={
        "budget": {"max_rounds": 1, "max_cost_usd": 2.0, "max_wall_clock_s": 30,
                   "deadline": time.time() - 5, "max_no_progress_rounds": 2,
                   "on_no_progress": "pause"},
        "review": {"every": None},
        "autonomy": {"until_achieved": True},
    })
    state = goal.status(session_dir)
    state["created"] = time.time() - 100
    goal.write(session_dir, state)
    _set_artifact(project, "2.0")
    first = goal.advance(session_dir, cost_usd=50.0)
    assert first["action"] == "continue"
    _set_artifact(project, "1.0")
    assert goal.advance(session_dir, cost_usd=60.0)["action"] == "continue"
    third = goal.advance(session_dir, cost_usd=70.0)
    assert third["action"] == "continue"
    assert "No progress" in third.get("detail", "")
    state = goal.status(session_dir)
    assert state["active"] is True and state["stopped_reason"] is None and state["paused_reason"] is None
    assert state["stops"] == 3 and state["no_progress_rounds"] == 2

    # Explicit true ignores budgets even when until_achieved is false; no-progress policy still applies.
    explicit_dir, explicit_project, _, _ = _start(tmp_path, artifact="1.0", name="explicit",
                                                  changes={
        "budget": {"max_rounds": 1, "max_cost_usd": 2.0, "deadline": time.time() - 5,
                   "max_no_progress_rounds": 1, "on_no_progress": "stop"},
        "review": {"every": None},
        "autonomy": {"until_achieved": False, "ignore_budgets": True},
    })
    _set_artifact(explicit_project, "1.0")
    assert goal.advance(explicit_dir, cost_usd=50.0)["action"] == "stopped"
    assert goal.status(explicit_dir)["stopped_reason"] == "no_progress"

    # Explicit false keeps hard budgets; explicit user off still stops an ignoring goal.
    false_dir, false_project, _, _ = _start(tmp_path, artifact="1.0", name="honored", changes={
        "budget": {"max_cost_usd": 2.0},
        "review": {"every": None},
        "autonomy": {"until_achieved": True, "ignore_budgets": False},
    })
    _set_artifact(false_project, "2.0")
    assert goal.advance(false_dir, cost_usd=2.5)["action"] == "stopped"
    assert goal.status(false_dir)["stopped_reason"] == "max_cost_usd"

    goal.stop(session_dir)
    assert goal.status(session_dir) is None

def test_ignore_budgets_hides_spec_limits_from_initial_continuation_and_review(isolated_home, tmp_path):
    budget = {"max_rounds": 1, "max_cost_usd": 2.0, "max_wall_clock_s": 30,
              "deadline": time.time() - 5}
    _, _, ignored_state, _ = _start(tmp_path, artifact="1.0", name="ignored-text", changes={
        "budget": budget,
        "review": {"every": None},
        "autonomy": {"until_achieved": True},
    })
    ignored_state["stops"] = 1
    initial = goal.initial_message(ignored_state["text"], ignored_state)
    assert "Budget: ignored by autonomy; continue until the goal is achieved." in initial
    for stale in ("1 rounds", "0 rounds", "$2.00", "30s", "by 20"):
        assert stale not in initial
    ignored_state["advice"] = {"round": 1, "text": "Keep going."}
    cont = goal.continuation(ignored_state)
    assert cont == "Target: not set\nReviewer advice: Keep going.\nkeep going, don't give up."
    for stale in ("Budget", "remaining", "0 of 1 rounds left", "cost limit", "left of", "$2.00"):
        assert stale not in cont
    for summary in (goal._state_summary(ignored_state),
                    goal._runner_state_summary(ignored_state, {})):
        assert "Budget left: ignored by autonomy (user controls externally)" in summary
        for stale in ("rounds left", "cost left", "wall clock left", "$2.00"):
            assert stale not in summary

    _, _, honored_state, _ = _start(tmp_path, artifact="1.0", name="honored-text", changes={
        "budget": budget,
        "review": {"every": None},
        "autonomy": {"until_achieved": True, "ignore_budgets": False},
    })
    honored_state["stops"] = 1
    initial = goal.initial_message(honored_state["text"], honored_state)
    assert "Budget: 1 rounds, $2.00, 30s, by " in initial
    honored_state["advice"] = {"round": 1, "text": "Keep going."}
    cont = goal.continuation(honored_state)
    assert cont == "Target: not set\nReviewer advice: Keep going.\nkeep going, don't give up."
    for summary in (goal._state_summary(honored_state),
                    goal._runner_state_summary(honored_state, {})):
        assert "Budget left: 1 rounds, $2.00, 30s, by " in summary
        assert "0 rounds left" in summary and "s wall clock left" in summary
    assert "$2.00 cost left" in goal._runner_state_summary(honored_state, {})


def test_reviewer_retries_transient_500_before_reporting_unavailable(isolated_home, tmp_path):
    reviewer = FakeChat([
        ("error", 500, {"error": {"message": "upstream failure"}}),
        ("error", 500, {"error": {"message": "upstream failure"}}),
        {"content": json.dumps({"verdict": "steer", "reason": "recovered", "advice": "Try again."})},
    ])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, artifact="1.0", name="retry500", changes={
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None},
        })
        result = goal.advance(session_dir)
        assert result["action"] == "continue" and "Try again." in result["message"]
        assert len(reviewer.requests) == 3
        state = goal.status(session_dir)
        assert state["reviews"] == 1 and state["reviewer_failures"] == 0
        assert state["last_review"] == "steer" and state["last_review_round"] == 1
    finally:
        reviewer.close()


def test_reviewer_persistent_500_stops_after_bounded_retries(isolated_home, tmp_path, monkeypatch):
    monkeypatch.setattr("freehand.runtime.agent.RETRY_DELAY_S", 0)
    reviewer = FakeChat([("error", 500, {"error": {"message": "upstream failure"}})] * 4)
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, artifact="1.0", name="fail500", changes={
            "review": {"every": 1, "allow_achieved": False, "stall_rounds": None},
        })
        result = goal.advance(session_dir)
        assert result["action"] == "continue" and "HTTP 500" in result.get("detail", "")
        assert len(reviewer.requests) == 4
        state = goal.status(session_dir)
        assert state["reviewer_failures"] == 1 and state["last_review"] == "unavailable"
    finally:
        reviewer.close()


def test_reviewer_request_sets_no_output_token_cap(isolated_home, tmp_path):
    reviewer = FakeChat([{"content": json.dumps({"verdict": "continue", "reason": "ok", "advice": ""})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "deepseek-flash", "auth": "none"})
        session_dir = tmp_path / "goal-session"
        (session_dir / ".state").mkdir(parents=True)
        outcome = goal._invoke_reviewer(session_dir, "review this", prompt="review prompt")
        assert outcome["ok"] is True
        sent = reviewer.requests[0]
        assert "max_tokens" not in sent and "max_completion_tokens" not in sent
    finally:
        reviewer.close()


def test_spec_reviews_and_steers_every_round_by_default(isolated_home, tmp_path):
    reviewer = FakeChat([
        {"content": json.dumps({"verdict": "steer", "reason": "round one",
                                "advice": "Try approach A."})},
        {"content": json.dumps({"verdict": "continue", "reason": "round two",
                                "advice": "Try approach B."})},
    ])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        project = tmp_path / "project"
        project.mkdir()
        (project / "artifact.txt").write_text("1.0", encoding="utf-8")
        spec = _base_spec(_metric_evaluator(project))
        spec.pop("review", None)
        spec["directions"] = ["Fallback direction A", "Fallback direction B"]
        spec_path = _write_spec(project, spec)
        session_dir = tmp_path / "session"
        state = goal.start_spec(session_dir, spec_path, cwd=project)
        assert state["spec"]["review"]["every"] == 2
        assert len(goal.REVIEW_V2_PROMPT) < 2200
        assert "steer" in goal.REVIEW_V2_PROMPT.lower()

        first = goal.advance(session_dir)
        assert first["action"] == "continue"
        assert first["message"] == "Target: not set\nkeep going, don't give up."
        assert "Reviewer advice:" not in first["message"] and len(reviewer.requests) == 0
        second = goal.advance(session_dir)
        assert second["action"] == "continue"
        assert "Reviewer advice: Try approach A." in second["message"]
        assert len(reviewer.requests) == 1
        state = goal.status(session_dir)
        assert state["reviews"] == 1 and state["last_review_round"] == 2
        assert state["advice"]["round"] == 2 and state["advice"]["text"] == "Try approach A."
    finally:
        reviewer.close()


def test_pause_stamps_partial_usage_and_session_tree_spend(isolated_home, tmp_path):
    project = tmp_path / "p"
    project.mkdir()
    parent = session.create(project, interactive=True)
    (parent / ".state").mkdir(exist_ok=True)
    (parent / ".state" / "meta.json").write_text(json.dumps({
        "turn": 5, "model_calls": 5, "input_tokens": 500, "cached_tokens": 100, "output_tokens": 50,
        "tool_calls": 4, "cost_usd": 0.5, "cost_known": True, "status": "running"}))
    child = session.create(project, interactive=False)
    (child / ".state").mkdir(exist_ok=True)
    info = json.loads((child / "session.json").read_text())
    info["parent"] = parent.name
    (child / "session.json").write_text(json.dumps(info))
    (child / ".state" / "meta.json").write_text(json.dumps({
        "model_calls": 3, "input_tokens": 300, "output_tokens": 30, "cost_usd": 0.25,
        "cost_known": True, "status": "done"}))
    goal.write(parent, {"text": "g", "active": True, "stops": 0, "version": 2, "mode": "session",
                        "created": 1.0, "last_round_at": 1.0,
                        "usage_total": {"model_calls": 2, "input_tokens": 200, "output_tokens": 20,
                                        "cost_usd": 0.2, "cost_known": True}})
    paused = goal.pause(parent, reason="interrupted")
    assert paused["usage_total"]["model_calls"] == 5 and paused["usage_total"]["input_tokens"] == 500
    assert paused["usage_partial"]["model_calls"] == 3 and paused["usage_partial"]["input_tokens"] == 300
    assert paused["usage_partial"]["reason"] == "interrupted"
    children = paused["session_tree"]["children"]
    assert children["sessions"] == 1 and children["cost_usd"] == 0.25
    assert paused["session_tree"]["total"]["cost_usd"] == 0.75
    view = goal.present(paused, cost_usd=0.5)
    assert view["children"]["sessions"] == 1 and view["cost_usd"] == 0.75
    assert "children $0.25 (1 sessions)" in goal.describe(view)
    session.save_setting("goal_cost_reminder_usd", 0.7)
    paused["active"] = True
    paused.pop("cost_reminder_sent", None)
    goal.write(parent, paused)
    reminder = goal.cost_reminder(parent, 0.5)
    assert reminder is not None and "$0.75 spent" in reminder
    resumed = goal.resume(parent)
    assert resumed["last_round_at"] > 1.0


def test_consecutive_boundary_checkpoints_count_as_a_no_progress_round(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="5.0", name="streak",
                                        changes={"review": {"every": None, "allow_achieved": False,
                                                             "stall_rounds": None}})
    goal.advance(session_dir)
    log = session_dir / "log"
    log.mkdir(parents=True, exist_ok=True)

    def boundary_cut(n: int):
        state = goal.status(session_dir)
        with open(log / "journal.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": "goal_round_boundary", "reason": "seconds",
                                "ts": state["last_round_at"] + 1}) + "\n")
        goal.advance(session_dir)
        return goal.status(session_dir)

    first = boundary_cut(1)
    assert first["last_eval"]["checkpoint"] == "seconds" and first["no_progress_rounds"] == 1
    assert first["checkpoint_rounds"] == 1
    second = boundary_cut(2)
    assert second["last_eval"]["checkpoint"] == "seconds" and second["no_progress_rounds"] == 2
    assert second["checkpoint_rounds"] == 2 and "No-progress rounds: 2" in goal._state_summary(second)
    # An artifact change that is kept resets the streak.
    _set_artifact(project, "6.0")
    goal.advance(session_dir)
    state = goal.status(session_dir)
    assert state["no_progress_rounds"] == 0 and state["checkpoint_streak"] == 0
    assert goal.verify(session_dir)["ok"] is True


def test_poll_classification_separates_waiting_from_launching():
    assert goal._is_poll_command("sleep 30; cat /tmp/log; pgrep -af solver")
    assert goal._is_poll_command("date; tail -3 /tmp/log; sleep 20")
    assert goal._is_poll_command("cd /work && sleep 10; cat out.log")
    assert goal._is_poll_command("cat /tmp/sched.log; ps aux | grep sched | wc -l")
    assert not goal._is_poll_command("cd /work && python3 solve.py & sleep 2; cat log")
    assert not goal._is_poll_command("cd /work && nohup nice python3 run.py > /tmp/o 2>&1 &")
    assert not goal._is_poll_command("cat > /tmp/brief.md <<'EOF'\nsleep 1\nEOF")
    assert not goal._is_poll_command("python3 -c 'import time; time.sleep(2)'")


def test_round_activity_separates_mixed_wait_work_and_long_foreground_calls():
    events = [
        {"kind": "tool_call", "call_id": "a", "args": json.dumps(
            {"command": "python3 write_notes.py; sleep 180; tail log"})},
        {"kind": "tool_result", "call_id": "a", "duration_s": 180.0, "exit_code": 0},
        {"kind": "tool_call", "call_id": "b", "args": json.dumps({"command": "python3 train.py"})},
        {"kind": "tool_result", "call_id": "b", "duration_s": 50.0, "exit_code": 0},
        {"kind": "tool_call", "call_id": "c", "args": json.dumps({"command": "sleep 30; tail log"})},
        {"kind": "tool_result", "call_id": "c", "duration_s": 30.0, "exit_code": 0},
        {"kind": "tool_call", "call_id": "d", "args": json.dumps({"command": "python3 fail.py"})},
        {"kind": "tool_result", "call_id": "d", "duration_s": 2.0, "exit_code": 1},
        {"kind": "tool_background", "call_id": "e", "job": 1, "command": "python3 slow.py"},
    ]
    activity = goal._round_activity(events, {})
    assert activity["poll_calls"] == 1 and activity["poll_wait_s"] == 30.0
    assert activity["mixed_calls"] == 1 and activity["mixed_wait_s"] == 180.0
    assert activity["experiment_calls"] == 1 and activity["experiment_s"] == 50.0
    assert activity["long_calls"] == 3 and activity["long_s"] == 260.0
    assert activity["failed_tool_calls"] == 1 and activity["nonzero_exits"] == 1
    assert activity["background_jobs"] == 1
    assert activity["method"] == "python3 train.py"


def test_round_activity_pairs_results_by_call_id_not_completion_order():
    events = [
        {"kind": "tool_call", "call_id": "a", "args": json.dumps({"command": "sleep 10; tail log"})},
        {"kind": "tool_call", "call_id": "b", "args": json.dumps({"command": "python3 train.py"})},
        {"kind": "tool_result", "call_id": "b", "duration_s": 50.0, "exit_code": 0},
        {"kind": "tool_result", "call_id": "a", "duration_s": 10.0, "exit_code": 0},
    ]
    activity = goal._round_activity(events, {})
    assert activity["poll_calls"] == 1 and activity["poll_wait_s"] == 10.0
    assert activity["experiment_calls"] == 1 and activity["experiment_s"] == 50.0


def test_round_activity_prefers_the_last_substantive_command_for_method():
    events = [
        {"kind": "tool_call", "args": json.dumps({"command": "python3 train.py", "description": "Train model"})},
        {"kind": "tool_result", "duration_s": 50.0, "exit_code": 0},
        {"kind": "tool_call", "args": json.dumps({"command": "sleep 30; cat log",
                                                  "description": "Check training log"})},
        {"kind": "tool_result", "duration_s": 30.0, "exit_code": 0},
    ]
    state: dict = {}
    activity = goal._round_activity(events, state)
    assert activity["method"] == "Train model"
    assert activity["poll_calls"] == 1 and activity["experiment_calls"] == 1
    only_polls = [{"kind": "tool_call", "args": json.dumps({"command": "sleep 10; cat log",
                                                            "description": "Wait for job"})},
                  {"kind": "tool_result", "duration_s": 10.0, "exit_code": 0}]
    assert goal._round_activity(only_polls, {})["method"] == "Wait for job"


def test_boundary_metadata_and_activity_totals_are_recorded(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="5.0", name="boundarymeta",
                                        changes={"review": {"every": None, "allow_achieved": False,
                                                             "stall_rounds": None}})
    goal.advance(session_dir)
    state = goal.status(session_dir)
    log = session_dir / "log"
    log.mkdir(parents=True, exist_ok=True)
    with open(log / "journal.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "goal_round_boundary", "reason": "seconds",
                            "ts": state["last_round_at"] + 1, "seconds": 1863.4,
                            "limit": 1800, "overrun": 63.4}) + "\n")
        for i in range(1000):
            f.write(json.dumps({"kind": "note", "ts": state["last_round_at"] + 2,
                                "text": f"{i}:" + "x" * 80}) + "\n")
    goal.advance(session_dir)
    record = _records(session_dir)[-1]
    assert record["decision"] == "discard" and record["checkpoint"] == "seconds"
    assert record["boundary"]["reason"] == "seconds" and record["boundary"]["overrun"] == 63.4
    state = goal.status(session_dir)
    rounds = state["activity_totals"]["rounds"]
    assert rounds >= 2 and state["activity_totals"]["poll_calls"] == 0
    assert f"Activity totals: {rounds} rounds" in goal._state_summary(state)
    assert "boundary seconds overrun 63.4s" in goal._activity_text(record)


def test_identical_artifacts_share_one_stored_copy(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="1.0", name="dedupe")
    goal.advance(session_dir)
    goal.advance(session_dir)
    records = _records(session_dir)
    first, second = records[1]["artifact"], records[2]["artifact"]
    assert first["sha256"] == second["sha256"] and first["copy"] == second["copy"]
    copies = sorted(p.name for p in (session_dir / ".state" / "goal" / "attempts").glob("*/artifact*"))
    assert copies == ["artifact.txt"]
    _set_artifact(project, "2.0")
    goal.advance(session_dir)
    third = _records(session_dir)[3]["artifact"]
    assert third["sha256"] != first["sha256"] and third["copy"] != first["copy"]
    assert goal.verify(session_dir)["ok"] is True


def test_round_stats_record_cached_uncached_input_and_pruned_chars(isolated_home, tmp_path):
    session_dir, project, _, _ = _start(tmp_path, artifact="1.0", name="stats")
    log = session_dir / "log"
    log.mkdir(parents=True, exist_ok=True)
    (log / "journal.jsonl").write_text(
        json.dumps({"kind": "tool_outputs_pruned", "ts": 200, "chars_saved": 40,
                    "arguments_saved": 10, "reasoning_saved": 5}) + "\n", encoding="utf-8")
    (session_dir / ".state" / "meta.json").write_text(json.dumps({
        "turn": 3, "input_tokens": 20000, "cached_tokens": 14000, "output_tokens": 600,
        "model_calls": 6, "tool_calls": 8, "cost_usd": 0.05, "cost_known": True}), encoding="utf-8")
    _set_artifact(project, "2.0")
    goal.advance(session_dir)
    entry = goal.status(session_dir)["round_stats"][-1]
    assert entry["input_tokens"] == 20000 and entry["cached_tokens"] == 14000
    assert entry["uncached_tokens"] == 6000 and entry["pruned_chars"] == 55
    assert entry["decision"] == "keep" and entry["cost_usd"] == 0.05


def test_review_trigger_considers_time_and_accumulated_cost(isolated_home):
    import time as _time
    now = _time.time()
    review = {"every": None, "allow_achieved": False, "stall_rounds": None,
              "every_seconds": 60, "every_cost_usd": 2.0}
    state = {"version": 2, "mode": "session", "created": now, "cost_start": 0.0,
             "spec": {"review": review}}
    assert not goal._review_extra_trigger(state, 0.5)
    assert goal._review_extra_trigger({**state, "created": now - 120}, 0.5)
    recent = {**state, "created": now - 120, "last_review_at": now - 5}
    assert not goal._review_extra_trigger(recent, 0.5)
    assert goal._review_extra_trigger({**state, "last_review_spend_usd": 0.5}, 2.6)
    assert not goal._review_extra_trigger({**state, "last_review_spend_usd": 1.0}, 2.6)


def test_reviewer_contract_patch_cannot_overwrite_spec_or_manifest(isolated_home, tmp_path):
    project = tmp_path / "project"
    (project / "goal").mkdir(parents=True)
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    spec = _merge(_base_spec(_metric_evaluator(project)), {"budget": {"max_rounds": 5}})
    spec_path = _write_spec(project, spec, name="goal/spec.json")
    session_dir = tmp_path / "session"
    state = goal.start_spec(session_dir, spec_path, cwd=project)
    changed, error = goal._apply_contract_patch(session_dir, state, project, {
        "files": [{"path": "goal/spec.json", "content": "{}"}]})
    assert changed is False and "may not overwrite" in (error or "")
    changed, error = goal._apply_contract_patch(session_dir, state, project, {
        "files": [{"path": "goal/frozen.json", "content": "{}"}]})
    assert changed is False and "may not overwrite" in (error or "")
    assert json.loads((project / "goal" / "spec.json").read_text(encoding="utf-8"))["version"] == 2


def test_recent_context_reserves_room_for_latest_assistant_handoff(tmp_path):
    session_dir = tmp_path / "session"
    log = session_dir / "log"
    log.mkdir(parents=True)
    handoff = "Round 7 kept score 123159. " + ("finding " * 200)
    with open(log / "journal.jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "assistant", "text": handoff}) + "\n")
        for i in range(40):
            f.write(json.dumps({"kind": "tool_call", "args": json.dumps(
                {"command": f"python3 probe_{i}.py", "description": "Probe " + "x" * 300})}) + "\n")
            f.write(json.dumps({"kind": "tool_result", "exit_code": 0, "duration_s": 1.0,
                                "output": ""}) + "\n")
    text = goal._recent_context(session_dir, max_chars=6000)
    assert len(text) <= 6000
    assert "ASSISTANT HAND-OFF (unverified, latest assistant message): " in text
    assert " ".join(handoff.split()) in text


def test_failed_ask_does_not_move_review_baselines(isolated_home, tmp_path):
    reviewer = FakeChat([("error", 500, {"error": {"message": "upstream failure"}})] * 4
                        + [{"content": json.dumps({"verdict": "steer", "reason": "try B",
                                                   "advice": "Try B."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, name="ask-baseline", changes={
            "review": {"every": 100, "allow_achieved": False, "stall_rounds": None},
        })
        failed = goal.ask_reviewer(session_dir, "First question?")
        assert failed["ok"] is False
        state = goal.status(session_dir)
        assert state.get("last_review_at") is None
        assert state["reviewer_failures"] == 1
        ok = goal.ask_reviewer(session_dir, "Second question?")
        assert ok["ok"] is True and "Try B." in ok["advice"]
        state = goal.status(session_dir)
        assert isinstance(state.get("last_review_at"), float)
        assert state["reviews"] == 1
    finally:
        reviewer.close()


def test_failed_periodic_review_retries_next_stop(tmp_path):
    reviewer = FakeChat([{"content": "not json"},
                         {"content": '{"verdict":"steer","reason":"x","advice":"try B"}'}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir, _, _, _ = _start(tmp_path, changes={
            "review": {"every": 4, "allow_achieved": False, "stall_rounds": None}})
        for _ in range(4):
            goal.advance(session_dir)
        state = goal.status(session_dir)
        assert state["reviews"] == 0 and state["reviewer_failures"] == 1
        goal.advance(session_dir)
        state = goal.status(session_dir)
        assert state["reviews"] == 1 and state["advice"]["text"] == "try B"
        assert state["review_history"][-1]["trigger"] == "retry"
    finally:
        reviewer.close()
