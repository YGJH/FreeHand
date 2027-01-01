"""Headless `freehand goal`: run, resume, inspect and control the spec-driven /goal loop."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from fakes import FakeResponses, say
from freehand import cli, goal, session


def _write_script(project: Path, name: str, body: str) -> str:
    path = project / name
    path.write_text(body, encoding="utf-8")
    return f'"{sys.executable}" "{path}"'


def _metric_evaluator(project: Path, key: str = "score", name: str = "evaluator.py") -> str:
    return _write_script(project, name, (
        "import json, os\n"
        "from pathlib import Path\n"
        "path = Path(os.environ['GOAL_ARTIFACT'])\n"
        "value = float(path.read_text(encoding='utf-8').strip())\n"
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
        "review": {"every": None, "allow_achieved": False, "stall_rounds": None},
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
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def _project(tmp_path: Path, *, artifact: str = "1.0", changes: dict | None = None,
             name: str = "project") -> tuple[Path, Path]:
    project = tmp_path / name
    project.mkdir(parents=True, exist_ok=True)
    (project / "artifact.txt").write_text(artifact, encoding="utf-8")
    spec = _merge(_base_spec(_metric_evaluator(project)), changes or {})
    spec_path = _write_spec(project, spec)
    return project, spec_path


def _ledger(session_dir: Path) -> list[dict]:
    path = session_dir / ".state" / "goal" / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]


def test_goal_run_json_end_to_end_hits_target_and_continues_on_same_session(isolated_home, tmp_path, capsys):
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
    spec = _merge(_base_spec(evaluator), {"objective": "reach five", "success": {"target": 5.0}})
    _write_spec(project, spec)

    def reply(value: str, text: str):
        def respond(_body):
            artifact.write_text(value, encoding="utf-8")
            return [say(text)]
        return respond

    main = FakeResponses([reply("2.0", "round one"), reply("5.0", "round two")])
    try:
        session.save_setting("api_base", main.url)
        session.set_trust(project, True)
        rc = cli.main(["goal", "run", "--spec", "goal-spec.json", "--cwd", str(project), "--json"])
        assert rc == 0
        events = _json_lines(capsys.readouterr().out)
        kinds = [e.get("type") for e in events]
        assert "session" in kinds and "result" in kinds
        goal_events = [e for e in events if e.get("type") == "goal"]
        assert goal_events and goal_events[-1]["status"] == "achieved"
        assert all("state" in e for e in goal_events)
        result = [e for e in events if e.get("type") == "result"][-1]
        assert result["status"] == "achieved" and result["goal"]["achieved"] is True
        d = Path(result["session"])
        state = goal.status(d)
        assert state["achieved_by"] == "check" and state["stopped_reason"] is None
        assert state["stops"] == 2 and state["best"]["metric"] == 5.0
        assert int(counter.read_text()) == 3
        assert len(_ledger(d)) == 3
        assert len(main.requests) == 2
        items = json.loads((d / "transcript.json").read_text())["items"]
        users = [i["content"][0]["text"] for i in items if i.get("role") == "user"]
        assert "Goal:" in users[0] and any("Target:" in user for user in users)
        journal_users = [e.get("text", "") for e in map(json.loads, (d / "log" / "journal.jsonl")
                                                        .read_text(encoding="utf-8").splitlines())
                         if e.get("kind") == "user"]
        assert any("Goal: reach five" in row and "Baseline: metric 1.0" in row for row in journal_users)
        events = [json.loads(line) for line in
                  (d / "log" / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
        assert not any(e.get("kind") == "goal_context_reset" for e in events)
    finally:
        main.close()


def test_goal_run_max_rounds_stops_with_exit_3_and_readable_status(isolated_home, tmp_path, capsys):
    project, _ = _project(tmp_path, changes={"budget": {"max_rounds": 1}})
    main = FakeResponses([[say("step one")], [say("step two")]])
    try:
        session.save_setting("api_base", main.url)
        session.set_trust(project, True)
        rc = cli.main(["goal", "run", "--spec", "goal-spec.json", "--cwd", str(project)])
        assert rc == 3
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "Goal stopped" in combined or "max_rounds" in combined
        d = session.for_cwd(project, interactive_only=False)[0]["path"]
        state = goal.status(d)
        assert state["stopped_reason"] == "max_rounds" and state["active"] is False
        assert state["stops"] == 1
        assert len(main.requests) == 1
    finally:
        main.close()


def test_goal_score_evaluates_out_of_band(tmp_path, capsys):
    project, spec_path = _project(tmp_path, artifact="2.5")
    attempt = tmp_path / "attempt-001"
    rc = cli.main(["goal", "score", "--spec", str(spec_path), "--cwd", str(project),
                   "--attempt-dir", str(attempt), "--json"])
    assert rc == 0
    result = _json_lines(capsys.readouterr().out)[-1]
    assert result["valid"] is True and result["metric"] == 2.5
    assert result["fingerprint"] and result["artifact"]["path"] == "artifact.txt"
    assert (attempt / "artifact.txt").read_text(encoding="utf-8") == "2.5"
    assert cli.main(["goal", "score", "--spec", str(spec_path), "--cwd", str(project),
                     "--attempt-dir", str(tmp_path / "attempt-002")]) == 0
    assert "valid metric=2.5" in capsys.readouterr().out
    bad = cli.main(["goal", "score", "--spec", "missing.json", "--cwd", str(project),
                    "--attempt-dir", str(attempt), "--json"])
    assert bad == 2
    error = _json_lines(capsys.readouterr().out)[-1]
    assert error["error_code"] == "invalid_goal_spec"


def test_goal_run_invalid_or_missing_spec_exits_2_without_creating_a_session(isolated_home, tmp_path, capsys,
                                                                            monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    main = FakeResponses([])
    try:
        session.save_setting("api_base", main.url)
        rc = cli.main(["goal", "run", "--spec", "missing.json", "--cwd", str(project), "--json"])
        assert rc == 2
        captured = capsys.readouterr()
        assert "Cannot read goal spec" in captured.err
        errors = _json_lines(captured.out)
        assert errors[-1]["type"] == "result" and errors[-1]["status"] == "error"
        assert errors[-1]["error_code"] == "invalid_goal_spec"
        assert not main.requests
        root = session.sessions_dir()
        assert not root.exists() or not [p for p in root.iterdir() if p.is_dir()]

        bad = project / "bad.json"
        bad.write_text(json.dumps({"version": 1}), encoding="utf-8")
        assert cli.main(["goal", "run", "--spec", str(bad), "--cwd", str(project)]) == 2
        assert not main.requests

        spec_path = _write_spec(project, _base_spec(_metric_evaluator(project)), "raises.json")
        real_start = goal.start_spec

        def explode(*args, **kwargs):
            raise goal.GoalError("start failed after validation")

        monkeypatch.setattr(goal, "start_spec", explode)
        rc = cli.main(["goal", "run", "--spec", str(spec_path), "--cwd", str(project), "--json"])
        monkeypatch.setattr(goal, "start_spec", real_start)
        assert rc == 2
        errors = _json_lines(capsys.readouterr().out)
        assert errors[-1]["status"] == "error" and "start failed" in errors[-1]["summary"]
        assert not root.exists() or not [p for p in root.iterdir() if p.is_dir()]
        assert not main.requests
    finally:
        main.close()


def test_goal_resume_sends_continuation_and_advances_ledger(isolated_home, tmp_path, capsys):
    project, spec_path = _project(tmp_path, changes={"success": {"target": 5.0},
                                                     "budget": {"max_rounds": 4}})
    artifact = project / "artifact.txt"
    main = FakeResponses([])
    try:
        session.save_setting("api_base", main.url)
        session.set_trust(project, True)
        d = session.create(project, interactive=False)
        goal.start_spec(d, spec_path, cwd=project)
        artifact.write_text("2.0", encoding="utf-8")
        assert goal.advance(d)["action"] == "continue"
        assert goal.status(d)["stops"] == 1
        goal.pause(d, reason="user_paused")
        main.script.append(lambda _body: (artifact.write_text("5.0", encoding="utf-8"), [say("done")])[1])
        rc = cli.main(["goal", "resume", d.name, "--json"])
        assert rc == 0
        events = _json_lines(capsys.readouterr().out)
        assert events[-1]["type"] == "result" and events[-1]["status"] == "achieved"
        state = goal.status(d)
        assert state["achieved"] is True and state["achieved_by"] == "check"
        assert state["stops"] == 2 and state["best"]["metric"] == 5.0
        assert len(_ledger(d)) == 3
        assert len(main.requests) == 1
        sent = json.dumps(main.requests[0])
        assert "Target:" in sent and "keep going, don't give up." in sent
        # Resuming an achieved goal prints its status and makes no model request.
        rc = cli.main(["goal", "resume", d.name, "--json"])
        assert rc == 0
        shown = _json_lines(capsys.readouterr().out)[-1]
        assert shown["status"] == "achieved" and shown["goal"]["achieved"] is True
        assert len(main.requests) == 1
    finally:
        main.close()


def test_goal_resume_no_session_or_no_goal_exits_2(isolated_home, tmp_path, capsys):
    project, spec_path = _project(tmp_path)
    main = FakeResponses([])
    try:
        session.save_setting("api_base", main.url)
        session.set_trust(project, True)
        assert cli.main(["goal", "resume", "nope", "--json"]) == 2
        output = _json_lines(capsys.readouterr().out)[-1]
        assert output["status"] == "error" and output["error_code"] == "session_not_found"
        d = session.create(project, interactive=False)
        assert cli.main(["goal", "resume", d.name]) == 2
        assert "No goal is set" in capsys.readouterr().err
        assert not main.requests
    finally:
        main.close()


def test_goal_status_json_human_and_missing_goal_or_session(isolated_home, tmp_path, capsys, monkeypatch):
    project, spec_path = _project(tmp_path)
    d = session.create(project, interactive=False)
    goal.start_spec(d, spec_path, cwd=project)
    monkeypatch.chdir(project)
    assert cli.main(["goal", "status", "--json"]) == 0
    shown = _json_lines(capsys.readouterr().out)[-1]
    assert shown["text"] == "raise the score" and shown["active"] is True and shown["rounds"] == 0
    assert cli.main(["goal", "status", d.name]) == 0
    human = capsys.readouterr().out
    assert "Goal: raise the score" in human and "round 0" in human
    other = session.create(project / "other", interactive=False)
    assert cli.main(["goal", "status", other.name, "--json"]) == 2
    error = _json_lines(capsys.readouterr().out)[-1]
    assert error["error_code"] == "no_goal"
    (tmp_path / "empty").mkdir()
    monkeypatch.chdir(tmp_path / "empty")
    assert cli.main(["goal", "status"]) == 2
    assert "No session" in capsys.readouterr().err


def test_goal_pause_done_final_off_lifecycle_and_exit_codes(isolated_home, tmp_path, capsys):
    project, spec_path = _project(tmp_path)
    d = session.create(project, interactive=False)
    goal.start_spec(d, spec_path, cwd=project)
    assert cli.main(["goal", "pause", d.name, "--json"]) == 0
    out = _json_lines(capsys.readouterr().out)[-1]
    assert out["message"] == "Goal paused." and out["goal"]["active"] is False
    assert goal.status(d)["paused_reason"] == "user_paused"
    assert cli.main(["goal", "done", d.name, "--json"]) == 0
    out = _json_lines(capsys.readouterr().out)[-1]
    assert out["status"] == "achieved" and out["goal"]["achieved"] is True
    assert goal.status(d)["achieved_by"] == "human"
    assert cli.main(["goal", "off", d.name, "--json"]) == 0
    out = _json_lines(capsys.readouterr().out)[-1]
    assert out["goal"] is None and out["message"] == "Goal cleared"
    assert goal.status(d) is None
    assert cli.main(["goal", "pause", d.name]) == 2
    assert "No goal is set" in capsys.readouterr().err
    assert cli.main(["goal", "final", d.name]) == 2

    # A done with a failing final evaluation exits 3 and records final_failed.
    project2, spec_path2 = _project(tmp_path, name="project2",
                                    changes={"final": {"evaluate": _metric_evaluator(project),
                                                       "metric_key": "score", "direction": "max",
                                                       "target": 100.0}})
    d2 = session.create(project2, interactive=False)
    goal.start_spec(d2, spec_path2, cwd=project2)
    assert cli.main(["goal", "done", d2.name, "--json"]) == 3
    out = _json_lines(capsys.readouterr().out)[-1]
    assert out["status"] == "stopped" and out["goal"]["achieved"] is False
    assert goal.status(d2)["stopped_reason"] == "final_failed"


def test_goal_final_continue_achieved_stopped_and_error(isolated_home, tmp_path, capsys):
    (tmp_path / "p-continue").mkdir()
    project, _ = _project(tmp_path, name="p-continue",
                          changes={"final": {"evaluate": _metric_evaluator(tmp_path / "p-continue"),
                                             "metric_key": "score", "direction": "max",
                                             "target": 100.0}})
    d = session.create(project, interactive=False)
    spec_path = project / "goal-spec.json"
    goal.start_spec(d, spec_path, cwd=project)
    assert cli.main(["goal", "final", d.name, "--json"]) == 0
    out = _json_lines(capsys.readouterr().out)[-1]
    assert out["status"] == "continue" and out["goal"]["achieved"] is False
    assert cli.main(["goal", "final", d.name, "--json"]) == 2
    error = _json_lines(capsys.readouterr().out)[-1]
    assert error["status"] == "error" and "already ran" in error["summary"]

    (tmp_path / "p-achieved").mkdir()
    project2, _ = _project(tmp_path, name="p-achieved",
                           changes={"final": {"evaluate": _metric_evaluator(tmp_path / "p-achieved"),
                                              "metric_key": "score", "direction": "max",
                                              "target": 0.0}})
    d2 = session.create(project2, interactive=False)
    goal.start_spec(d2, project2 / "goal-spec.json", cwd=project2)
    assert cli.main(["goal", "final", d2.name, "--json"]) == 0
    out = _json_lines(capsys.readouterr().out)[-1]
    assert out["status"] == "achieved" and out["goal"]["achieved"] is True
    assert goal.status(d2)["achieved_by"] == "final"

    project3, _ = _project(tmp_path, name="p-stopped")
    failing = _write_script(project3, "bad_final.py", "import sys\nsys.exit(1)\n")
    spec3 = _merge(_base_spec(_metric_evaluator(project3)), {
        "final": {"evaluate": failing, "metric_key": "score", "direction": "max", "target": 5.0}})
    _write_spec(project3, spec3)
    d3 = session.create(project3, interactive=False)
    goal.start_spec(d3, project3 / "goal-spec.json", cwd=project3)
    assert cli.main(["goal", "final", d3.name, "--json"]) == 3
    out = _json_lines(capsys.readouterr().out)[-1]
    assert out["status"] == "stopped" and out["goal"]["achieved"] is False
    assert goal.status(d3)["stopped_reason"] == "final_failed"


def test_goal_ask_wraps_long_advice_so_tool_output_lines_stay_readable(isolated_home, tmp_path, capsys,
                                                                     monkeypatch):
    project, spec_path = _project(tmp_path)
    d = session.create(project, interactive=False)
    goal.start_spec(d, spec_path, cwd=project)
    words = " ".join(f"word{i}" for i in range(120))
    monkeypatch.setattr(goal, "ask_reviewer", lambda session_dir, question: {
        "ok": True, "advice": words, "contract_changed": False})
    assert cli.main(["goal", "ask", "what next?", d.name]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) > 1 and max(len(line) for line in lines) <= 100
    assert " ".join(lines) == words
    # JSON stays machine-readable and complete.
    assert cli.main(["goal", "ask", "what next?", d.name, "--json"]) == 0
    payload = _json_lines(capsys.readouterr().out)[-1]
    assert payload["advice"] == words
