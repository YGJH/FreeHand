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
        status, result = client.request(at + "/goal", {"text": "solve the task"})
        assert status == 200 and result["result"] == "started"
        wait_until(lambda: client.request(at)[1]["state"]["goal"]["achieved"] is True, what="goal achieved")
        state = client.request(at)[1]["state"]
        assert state["goal"]["active"] is False and state["goal"]["reviews"] == 1
        assert state["goal"]["rounds"] == 3 and state["goal"]["next_review"] is None
        assert "cost_usd" in state["goal"] and "elapsed_s" in state["goal"]
        assert len(main.requests) == 3 and len(reviewer.requests) == 1
        assert "working three" in json.dumps(client.request(at)[1]["history"])
        # The same command can show status and clear an unfinished goal.
        assert client.request(at + "/goal", {"text": ""})[1]["goal"]["achieved"] is True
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
    finally:
        client.close()
