"""Automatic /goal setup: the model authors the evaluator/brief/spec, core validates, freezes and reuses it."""
from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path

import pytest

from fakes import FakeResponses, say
from repl_driver import wait_until
from freehand import cli, goal, session


def _evaluator_body(scale: float = 1.0) -> str:
    return (
        "import json, os\n"
        "from pathlib import Path\n"
        "raw = Path(os.environ['GOAL_ARTIFACT']).read_text(encoding='utf-8').strip()\n"
        "value = float(raw)\n"
        f"print(json.dumps({{'score': value * {scale!r}}}))\n"
    )


def _command(project: Path, rel: str) -> str:
    return f'"{sys.executable}" "{project / rel}"'


def _write_contract(project: Path, *, objective: str = "raise the score",
                    target: float | None = 5.0, scale: float = 1.0,
                    write_evaluator: bool = True, evaluator_body: str | None = None,
                    brief_text: str | None = None, frozen_files: list[str] | None = None,
                    budget: dict | None = None, evaluator_name: str = "goal/evaluate.py") -> None:
    if write_evaluator:
        body = evaluator_body if evaluator_body is not None else _evaluator_body(scale)
        eval_path = project / evaluator_name
        eval_path.parent.mkdir(parents=True, exist_ok=True)
        eval_path.write_text(body, encoding="utf-8")
    brief_path = project / "goal" / "brief.md"
    brief_path.parent.mkdir(parents=True, exist_ok=True)
    brief_path.write_text(brief_text or (
        "# Goal brief\n\n"
        f"Goal: {objective}.\n"
        "Artifact: artifact.txt.\n"
        "Metric: score from goal/evaluate.py.\n"
        "Rules: Do not talk to other competitors.\n"
    ), encoding="utf-8")
    success: dict = {
        "evaluate": _command(project, evaluator_name),
        "metric_key": "score",
        "direction": "max",
        "artifact": "artifact.txt",
        "min_delta": 1e-9,
        "repeats": 1,
        "timeout_s": 10,
        "frozen_files": frozen_files if frozen_files is not None else [evaluator_name],
    }
    if target is not None:
        success["target"] = target
    spec = {
        "version": 2,
        "objective": objective,
        "brief": "goal/brief.md",
        "success": success,
        "budget": budget or {},
        "review": {"every": None, "allow_achieved": False, "stall_rounds": None},
        "rules": ["Do not talk to other competitors."],
        "autonomy": {"until_achieved": True, "needs_human_pauses": False, "ignore_budgets": True},
        "versioning": {"git": True, "branch_prefix": "goal/", "push": False},
    }
    (project / "goal" / "spec.json").write_text(json.dumps(spec, indent=1), encoding="utf-8")


def _ledger(session_dir: Path) -> list[dict]:
    path = session_dir / ".state" / "goal" / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_parse_command_auto_flag_and_errors():
    assert goal.parse_command("--auto improve the solver") == {"action": "auto", "text": "improve the solver"}
    assert goal.parse_command("  --auto   fix   the  parser  ") == {"action": "auto", "text": "fix   the  parser"}
    assert goal.parse_command("--auto - x") == {"action": "auto", "text": "- x"}
    assert goal.parse_command("--AUTO improve") == {"action": "text", "text": "--AUTO improve"}
    assert goal.parse_command("--spec spec.json") == {"action": "spec", "path": "spec.json"}
    assert goal.parse_command("pause") == {"action": "pause"}
    assert goal.parse_command("plain goal") == {"action": "text", "text": "plain goal"}
    for bad in ("--auto", "--auto   ", "--auto\n"):
        with pytest.raises(goal.GoalError):
            goal.parse_command(bad)


def test_start_auto_fresh_builds_setup_state_prompt_and_presentation(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    session_dir = tmp_path / "session"
    state = goal.start_auto(session_dir, "  Improve   the solver  ", cwd=project)
    normalized = "Improve the solver"
    assert state["version"] == 2 and state["mode"] == "setup"
    assert state["text"] == normalized and state["active"] is True and state["achieved"] is False
    assert state["cwd"] == str(project.resolve())
    assert state["spec_path"] == "goal/spec.json" and state["frozen_path"] == "goal/frozen.json"
    assert state["goal_hash"] == hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    assert state["setup_rounds"] == 0 and state["setup_history"] == []
    assert state["last_error"] is None and state["paused_reason"] is None and state["stopped_reason"] is None
    assert state["achieved_by"] is None and state["best"] is None and state["last_eval"] is None
    assert state["no_progress_rounds"] == 0
    assert not (project / "goal" / "frozen.json").exists()
    assert not (session_dir / ".state" / "goal" / "ledger.jsonl").exists()
    assert goal.status(session_dir) == state

    prompt = goal.setup_prompt(state)
    for needle in ("Improve the solver", "Research this task", "short goal/brief.md", "goal/spec.json",
                   "goal/brief.md", "goal/frozen.json", "frozen_files", "metric_key", "until_achieved",
                   "ignore_budgets", "versioning", "reuse an existing evaluator file only if", "rewrite it"):
        assert needle in prompt
    assert "Existing contract" not in prompt

    shown = goal.present(goal.status(session_dir))
    assert shown["mode"] == "setup" and shown["setup_round"] == 0
    text = goal.describe(shown)
    assert "setup" in text and "setup round 0" in text
    verification = goal.verify(session_dir)
    assert verification["ok"] is False and verification["mode"] == "setup" and verification["issues"]

    with pytest.raises(goal.GoalError):
        goal.start_auto(session_dir, "   ", cwd=project)
    with pytest.raises(goal.GoalError):
        goal.start_auto(session_dir, "goal", cwd=tmp_path / "missing")


def test_setup_prompt_notes_existing_contract(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _write_contract(project)
    session_dir = tmp_path / "session"
    state = goal.start_auto(session_dir, "raise the score", cwd=project)
    assert state["mode"] == "setup"
    prompt = goal.setup_prompt(state)
    assert "Existing contract" in prompt
    assert "goal/spec.json" in prompt and "goal/brief.md" in prompt

    # A frozen contract for another goal is called out as stale so setup rewrites it.
    manifest = {"version": 1, "goal_text": "another goal",
                "goal_hash": hashlib.sha256(b"another goal").hexdigest()}
    (project / "goal" / "frozen.json").write_text(json.dumps(manifest), encoding="utf-8")
    stale_prompt = goal.setup_prompt(state)
    assert "different goal" in stale_prompt and "rewrite it for this task" in stale_prompt


@pytest.mark.parametrize("case", ["missing", "invalid_json", "empty_frozen", "failing_evaluator", "bad_metric"])
def test_advance_setup_rejects_bad_contract_and_keeps_feedback(tmp_path, case):
    root = tmp_path / case
    project = root / "project"
    project.mkdir(parents=True)
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    session_dir = root / "session"
    state = goal.start_auto(session_dir, "raise the score", cwd=project)
    assert state["mode"] == "setup"
    if case == "invalid_json":
        (project / "goal").mkdir(exist_ok=True)
        (project / "goal" / "spec.json").write_text("{not json", encoding="utf-8")
    elif case == "empty_frozen":
        _write_contract(project, frozen_files=[])
    elif case == "failing_evaluator":
        _write_contract(project, evaluator_body="import sys\nsys.exit(2)\n")
    elif case == "bad_metric":
        _write_contract(project, evaluator_body="import json\nprint(json.dumps({'score': 'nope'}))\n")

    decision = goal.advance(session_dir)
    assert decision["action"] == "continue"
    assert decision["detail"] and decision["message"].startswith(decision["detail"])
    assert goal.setup_prompt(state) in decision["message"]
    updated = goal.status(session_dir)
    assert updated["mode"] == "setup" and updated["active"] is True
    assert updated["setup_rounds"] == 1
    assert updated["last_error"] == decision["detail"]
    assert updated["setup_history"][0]["round"] == 1
    assert updated["setup_history"][0]["error"] == decision["detail"]
    assert isinstance(updated["setup_history"][0]["at"], (int, float))
    assert goal.setup_prompt(updated) in decision["message"]
    assert not (project / "goal" / "frozen.json").exists()
    assert not (session_dir / ".state" / "goal" / "ledger.jsonl").exists()


def test_advance_setup_history_is_bounded_to_last_five(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    session_dir = tmp_path / "session"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    for _ in range(6):
        assert goal.advance(session_dir)["action"] == "continue"
    state = goal.status(session_dir)
    assert state["setup_rounds"] == 6
    assert [row["round"] for row in state["setup_history"]] == [2, 3, 4, 5, 6]
    assert len(state["setup_history"]) == 5


def test_valid_setup_freezes_manifest_starts_goal_and_protects_frozen_files(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    session_dir = tmp_path / "session"
    state = goal.start_auto(session_dir, "raise the score", cwd=project)
    assert state["mode"] == "setup"
    _write_contract(project, objective="raise the score", target=5.0)

    decision = goal.advance(session_dir)
    assert decision["action"] == "continue"
    assert "Goal: raise the score" in decision["message"]
    assert "Do not talk to other competitors." in decision["message"]
    assert "Baseline: metric 1.0" in decision["message"]
    started = goal.status(session_dir)
    assert started.get("mode") != "setup" and started["active"] is True
    assert started["text"] == "raise the score"
    spec = goal.load_spec(project / "goal" / "spec.json", project)
    evaluator_sha = _sha(project / "goal" / "evaluate.py")
    assert started["spec_hash"] == goal._spec_hash(spec)
    assert started["frozen"] == {"goal/evaluate.py": evaluator_sha}
    assert started["baseline"]["valid"] is True and started["baseline"]["metric"] == 1.0
    assert started["stops"] == 0
    ledger = _ledger(session_dir)
    assert len(ledger) == 1 and ledger[0]["attempt"] == "000"
    assert ledger[0]["decision"] == "baseline" and ledger[0]["metric"] == 1.0

    manifest = json.loads((project / "goal" / "frozen.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 1
    assert manifest["goal_text"] == "raise the score"
    assert manifest["goal_hash"] == hashlib.sha256(b"raise the score").hexdigest()
    assert manifest["spec_path"] == "goal/spec.json"
    assert manifest["spec_hash"] == goal._spec_hash(spec)
    assert manifest["frozen"] == {"goal/evaluate.py": evaluator_sha}
    assert manifest["baseline"] == {"valid": True, "metric": 1.0}
    assert isinstance(manifest["frozen_at"], (int, float))

    assert goal._frozen_changed(started, project) == []
    (project / "goal" / "evaluate.py").write_text(_evaluator_body(scale=2.0), encoding="utf-8")
    assert goal._frozen_changed(started, project) == ["goal/evaluate.py"]
    paused = goal.advance(session_dir)
    assert paused["action"] == "paused" and "Frozen files changed" in paused["message"]
    after = goal.status(session_dir)
    assert after["active"] is False and after["paused_reason"] == "frozen_files_changed"


def test_start_auto_reuses_valid_frozen_contract_unchanged(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("2.0", encoding="utf-8")
    first_session = tmp_path / "first"
    assert goal.start_auto(first_session, "raise the score", cwd=project)["mode"] == "setup"
    _write_contract(project, objective="raise the score", target=5.0)
    assert goal.advance(first_session)["action"] == "continue"
    manifest_before = (project / "goal" / "frozen.json").read_text(encoding="utf-8")
    evaluator_before = (project / "goal" / "evaluate.py").read_bytes()

    second_session = tmp_path / "second"
    reused = goal.start_auto(second_session, "  raise   the score ", cwd=project)
    assert reused.get("mode") != "setup"
    assert reused["active"] is True and reused["text"] == "raise the score"
    assert "setup_rounds" not in reused
    assert reused["frozen"] == {"goal/evaluate.py": hashlib.sha256(evaluator_before).hexdigest()}
    assert reused["baseline"]["valid"] is True and reused["baseline"]["metric"] == 2.0
    assert (project / "goal" / "evaluate.py").read_bytes() == evaluator_before
    assert (project / "goal" / "frozen.json").read_text(encoding="utf-8") == manifest_before
    ledger = _ledger(second_session)
    assert len(ledger) == 1 and ledger[0]["attempt"] == "000" and ledger[0]["metric"] == 2.0
    assert goal.verify(second_session)["ok"] is True


def test_target_change_setup_keeps_working_evaluator_unchanged_and_refreezes(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    first_session = tmp_path / "first"
    goal.start_auto(first_session, "raise the score to five", cwd=project)
    _write_contract(project, objective="raise the score to five", target=5.0)
    assert goal.advance(first_session)["action"] == "continue"
    evaluator_before = (project / "goal" / "evaluate.py").read_bytes()
    old_manifest = json.loads((project / "goal" / "frozen.json").read_text(encoding="utf-8"))

    second_session = tmp_path / "second"
    state = goal.start_auto(second_session, "raise the score to ten", cwd=project)
    assert state["mode"] == "setup" and state["text"] == "raise the score to ten"
    assert "Existing contract" in goal.setup_prompt(state)
    _write_contract(project, objective="raise the score to ten", target=10.0, write_evaluator=False,
                    brief_text="# Goal brief\n\nGoal: raise the score to ten.\n"
                               "Rules: Do not talk to other competitors.\n")
    decision = goal.advance(second_session)
    assert decision["action"] == "continue"
    assert (project / "goal" / "evaluate.py").read_bytes() == evaluator_before
    manifest = json.loads((project / "goal" / "frozen.json").read_text(encoding="utf-8"))
    spec = goal.load_spec(project / "goal" / "spec.json", project)
    assert manifest["goal_text"] == "raise the score to ten"
    assert manifest["goal_hash"] == hashlib.sha256(b"raise the score to ten").hexdigest()
    assert manifest["goal_hash"] != old_manifest["goal_hash"]
    assert manifest["spec_hash"] == goal._spec_hash(spec)
    assert manifest["spec_hash"] != old_manifest["spec_hash"]
    assert manifest["frozen"] == {"goal/evaluate.py": _sha(project / "goal" / "evaluate.py")}
    assert manifest["baseline"] == {"valid": True, "metric": 1.0}
    started = goal.status(second_session)
    assert started["spec"]["success"]["target"] == 10.0
    assert started["spec"]["objective"] == "raise the score to ten"
    assert started["frozen"] == manifest["frozen"]


def test_target_change_setup_rewrites_obsolete_evaluator(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    first_session = tmp_path / "first"
    goal.start_auto(first_session, "raise the score", cwd=project)
    _write_contract(project, objective="raise the score", target=5.0, scale=1.0)
    assert goal.advance(first_session)["action"] == "continue"
    old_sha = _sha(project / "goal" / "evaluate.py")

    second_session = tmp_path / "second"
    state = goal.start_auto(second_session, "double and raise the score", cwd=project)
    assert state["mode"] == "setup"
    assert "Existing contract" in goal.setup_prompt(state)
    _write_contract(project, objective="double and raise the score", target=10.0, scale=2.0)
    new_sha = _sha(project / "goal" / "evaluate.py")
    assert new_sha != old_sha
    decision = goal.advance(second_session)
    assert decision["action"] == "continue"
    manifest = json.loads((project / "goal" / "frozen.json").read_text(encoding="utf-8"))
    assert manifest["frozen"] == {"goal/evaluate.py": new_sha}
    assert manifest["baseline"] == {"valid": True, "metric": 2.0}
    started = goal.status(second_session)
    assert started["frozen"]["goal/evaluate.py"] == new_sha
    assert started["baseline"]["metric"] == 2.0
    assert started["spec"]["success"]["target"] == 10.0


def test_broken_frozen_evaluator_or_hash_mismatch_with_same_goal_returns_to_setup(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    first_session = tmp_path / "first"
    goal.start_auto(first_session, "raise the score", cwd=project)
    _write_contract(project, objective="raise the score", target=5.0)
    assert goal.advance(first_session)["action"] == "continue"
    manifest = json.loads((project / "goal" / "frozen.json").read_text(encoding="utf-8"))

    (project / "goal" / "evaluate.py").write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
    second_session = tmp_path / "second"
    state = goal.start_auto(second_session, "raise the score", cwd=project)
    assert state["mode"] == "setup"
    assert "Existing contract" in goal.setup_prompt(state)

    manifest["frozen"]["goal/evaluate.py"] = _sha(project / "goal" / "evaluate.py")
    (project / "goal" / "frozen.json").write_text(json.dumps(manifest), encoding="utf-8")
    third_session = tmp_path / "third"
    state = goal.start_auto(third_session, "raise the score", cwd=project)
    assert state["mode"] == "setup"

    _write_contract(project, objective="raise the score", target=5.0, scale=3.0)
    fixed_sha = _sha(project / "goal" / "evaluate.py")
    decision = goal.advance(third_session)
    assert decision["action"] == "continue"
    updated = json.loads((project / "goal" / "frozen.json").read_text(encoding="utf-8"))
    assert updated["frozen"] == {"goal/evaluate.py": fixed_sha}
    assert updated["baseline"] == {"valid": True, "metric": 3.0}
    started = goal.status(third_session)
    assert started.get("mode") != "setup" and started["active"] is True
    assert started["frozen"]["goal/evaluate.py"] == fixed_sha


def test_terminal_goal_auto_setup_end_to_end(isolated_home, tmp_path):
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

    project = tmp_path / "project"
    project.mkdir()
    artifact = project / "artifact.txt"
    artifact.write_text("1.0", encoding="utf-8")

    def setup_reply(_body):
        _write_contract(project, objective="raise the score to five", target=5.0)
        return [say("Goal files are ready.")]

    def goal_reply(_body):
        artifact.write_text("5.0", encoding="utf-8")
        return [say("Raised the artifact to five.")]

    main = FakeResponses([setup_reply, goal_reply])
    try:
        session.save_setting("api_base", main.url)
        d = session.create(project, interactive=True)
        console = Console(file=io.StringIO(), width=120)
        app = ui.Interactive(d, project, pt_output=DummyOutput(), console=console)
        assert app.handle("/goal --auto raise the score to five") is None
        wait_until(lambda: (goal.status(d) or {}).get("achieved") is True and not app.busy,
                   what="terminal auto goal achieved")
        state = goal.status(d)
        assert state["active"] is False and state["achieved"] is True
        assert state["achieved_by"] == "check" and state["best"]["metric"] == 5.0
        assert state["baseline"]["metric"] == 1.0 and state["stops"] == 1
        assert "Do not talk to other competitors." in state["spec"]["rules"]
        assert state["spec"]["autonomy"]["until_achieved"] is True
        assert state["spec"]["autonomy"]["ignore_budgets"] is True
        assert state["frozen"] == {"goal/evaluate.py": _sha(project / "goal" / "evaluate.py")}
        manifest = json.loads((project / "goal" / "frozen.json").read_text(encoding="utf-8"))
        assert manifest["goal_text"] == "raise the score to five"
        assert manifest["goal_hash"] == hashlib.sha256(b"raise the score to five").hexdigest()
        assert manifest["frozen"] == state["frozen"]
        assert manifest["baseline"] == {"valid": True, "metric": 1.0}
        assert len(main.requests) == 2
        users = [i["content"][0]["text"] for i in json.loads((d / "transcript.json").read_text())["items"]
                 if i.get("role") == "user"]
        goal_users = [text for text in users if "Goal: raise the score to five" in text]
        assert len(goal_users) == 1
        assert "Do not talk to other competitors." in goal_users[0]
        assert "Frozen files" in goal_users[0] and "goal/evaluate.py" in goal_users[0]
        journal_users = [e.get("text", "") for e in map(json.loads, (d / "log" / "journal.jsonl")
                                                        .read_text(encoding="utf-8").splitlines())
                         if e.get("kind") == "user"]
        assert any("Research this task" in row and "goal/spec.json" in row for row in journal_users)
        assert "Goal setup started" in console.file.getvalue()
        assert goal.verify(d)["ok"] is True
    finally:
        main.close()


def test_cli_goal_run_auto_end_to_end_ignores_budget_and_achieves(isolated_home, tmp_path, capsys):
    project = tmp_path / "project"
    project.mkdir()
    artifact = project / "artifact.txt"
    artifact.write_text("1.0", encoding="utf-8")

    def setup_reply(_body):
        _write_contract(project, objective="raise the score to five", target=5.0,
                        budget={"max_rounds": 1})
        return [say("Goal files are ready.")]

    def round_one(_body):
        artifact.write_text("2.0", encoding="utf-8")
        return [say("Improved to two.")]

    def round_two(_body):
        artifact.write_text("5.0", encoding="utf-8")
        return [say("Reached five.")]

    main = FakeResponses([setup_reply, round_one, round_two])
    try:
        session.save_setting("api_base", main.url)
        session.set_trust(project, True)
        rc = cli.main(["goal", "run", "--auto", "raise the score to five", "--cwd", str(project),
                       "--json"])
        assert rc == 0
        events = _json_lines(capsys.readouterr().out)
        goal_events = [row for row in events if row.get("type") == "goal"]
        result = [row for row in events if row.get("type") == "result"][-1]
        assert result["status"] == "achieved"
        assert result["goal"]["achieved"] is True
        assert goal_events[-1]["status"] == "achieved"
        d = Path(result["session"])
        state = goal.status(d)
        assert state["active"] is False and state["achieved"] is True
        assert state["stopped_reason"] is None
        assert state["stops"] == 2 and state["best"]["metric"] == 5.0
        assert "Do not talk to other competitors." in state["spec"]["rules"]
        assert state["spec"]["autonomy"]["until_achieved"] is True
        assert state["spec"]["autonomy"]["ignore_budgets"] is True
        assert state["frozen"] == {"goal/evaluate.py": _sha(project / "goal" / "evaluate.py")}
        manifest = json.loads((project / "goal" / "frozen.json").read_text(encoding="utf-8"))
        assert manifest["goal_text"] == "raise the score to five"
        assert manifest["baseline"] == {"valid": True, "metric": 1.0}
        assert len(main.requests) == 3
        assert [row["metric"] for row in _ledger(d)] == [1.0, 2.0, 5.0]
        users = [i["content"][0]["text"] for i in json.loads((d / "transcript.json").read_text())["items"]
                 if i.get("role") == "user"]
        assert any("raise the score to five" in user for user in users) and any("Verified best:" in user for user in users)
        journal_users = [e.get("text", "") for e in map(json.loads, (d / "log" / "journal.jsonl")
                                                        .read_text(encoding="utf-8").splitlines())
                         if e.get("kind") == "user"]
        assert any("raise the score to five" in row and "goal/spec.json" in row for row in journal_users)
        assert any("Baseline: metric 1.0" in row for row in journal_users)
        assert goal.verify(d)["ok"] is True
    finally:
        main.close()


def test_web_goal_auto_setup_end_to_end(isolated_home, tmp_path):
    from test_server import Client

    project = tmp_path / "project"
    project.mkdir()
    artifact = project / "artifact.txt"
    artifact.write_text("1.0", encoding="utf-8")

    def setup_reply(_body):
        _write_contract(project, objective="reach five", target=5.0)
        return [say("Goal files are ready.")]

    def goal_reply(_body):
        artifact.write_text("5.0", encoding="utf-8")
        return [say("Reached five.")]

    main = FakeResponses([setup_reply, goal_reply])
    client = Client(project)
    try:
        session.set_trust(client.hub.cwd, True)
        session.save_setting("api_base", main.url)
        sid = client.request("/api/sessions", {})[1]["id"]
        at = f"/api/sessions/{sid}"
        status, result = client.request(at + "/goal", {"text": "--auto reach five"})
        assert status == 200 and result["result"] == "started"
        assert result["state"]["goal"]["mode"] == "setup"
        wait_until(lambda: (client.request(at)[1]["state"]["goal"] or {}).get("achieved") is True,
                   what="web auto goal achieved")
        state = client.request(at)[1]["state"]
        assert state["goal"]["achieved_by"] == "check" and state["goal"]["rounds"] == 1
        assert state["goal"]["best_metric"] == 5.0
        assert "Do not talk to other competitors." in state["goal"]["spec"]["rules"]
        assert state["goal"]["spec"]["autonomy"]["ignore_budgets"] is True
        assert state["goal"]["frozen"] == {"goal/evaluate.py": _sha(project / "goal" / "evaluate.py")}
        history = json.dumps(client.request(at)[1]["history"])
        assert "Do not talk to other competitors." in history
        assert "Goal: reach five" in history
        d = session.for_cwd(project, interactive_only=False)[0]["path"]
        assert goal.verify(d)["ok"] is True
    finally:
        main.close()
        client.close()


def test_goal_run_requires_exactly_one_of_spec_or_auto(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    with pytest.raises(SystemExit) as missing:
        cli.main(["goal", "run", "--cwd", str(project)])
    assert missing.value.code == 2
    with pytest.raises(SystemExit) as both:
        cli.main(["goal", "run", "--spec", "a.json", "--auto", "b", "--cwd", str(project)])
    assert both.value.code == 2
