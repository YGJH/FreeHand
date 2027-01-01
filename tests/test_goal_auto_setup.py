"""/goal --auto starts immediately and lets the model create or update the contract while working."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from fakes import FakeResponses, say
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
                    evaluator_body: str | None = None,
                    frozen_files: list[str] | None = None,
                    budget: dict | None = None, evaluator_name: str = "goal/evaluate.py") -> None:
    body = evaluator_body if evaluator_body is not None else _evaluator_body(scale)
    eval_path = project / evaluator_name
    eval_path.parent.mkdir(parents=True, exist_ok=True)
    eval_path.write_text(body, encoding="utf-8")
    brief_path = project / "goal" / "brief.md"
    brief_path.parent.mkdir(parents=True, exist_ok=True)
    brief_path.write_text(f"# Goal brief\n\nGoal: {objective}.\nArtifact: artifact.txt.\n", encoding="utf-8")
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
        "autonomy": {"until_achieved": False, "needs_human_pauses": True, "ignore_budgets": False},
        "versioning": {"git": True, "branch_prefix": "goal/", "push": False},
    }
    (project / "goal" / "spec.json").write_text(json.dumps(spec, indent=1), encoding="utf-8")


def _ledger(session_dir: Path) -> list[dict]:
    path = session_dir / ".state" / "goal" / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_parse_command_auto_flag_and_errors():
    assert goal.parse_command("--auto improve the solver") == {"action": "auto", "text": "improve the solver"}
    assert goal.parse_command("  --auto   fix   the  parser  ") == {"action": "auto", "text": "fix   the  parser"}
    assert goal.parse_command("--auto - x") == {"action": "auto", "text": "- x"}
    assert goal.parse_command("--AUTO improve") == {"action": "text", "text": "--AUTO improve"}
    assert goal.parse_command("pause") == {"action": "pause"}
    assert goal.parse_command("plain goal") == {"action": "text", "text": "plain goal"}
    for bad in ("--auto", "--auto   ", "--auto\n"):
        with pytest.raises(goal.GoalError):
            goal.parse_command(bad)
    for removed in ("--spec spec.json", "--replace --spec spec.json"):
        with pytest.raises(goal.GoalError):
            goal.parse_command(removed)


def test_start_auto_fresh_starts_in_setup_mode(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    session_dir = tmp_path / "session"
    state = goal.start_auto(session_dir, "  Improve   the solver  ", cwd=project)
    assert state["version"] == 2 and state["mode"] == "setup"
    assert state["text"] == "Improve the solver" and state["active"] is True
    assert state["contract_pending"] is True and state["cwd"] == str(project.resolve())
    assert state["spec_path"] == "goal/spec.json"
    message = goal.initial_message(state["text"], state)
    assert message.startswith("Goal: Improve the solver")
    assert "goal/spec.json" in message and "freehand goal ask" in message
    assert "Do not stop to ask for a contract first" not in message
    assert "contract pending" in goal.describe(goal.present(goal.status(session_dir)))
    with pytest.raises(goal.GoalError):
        goal.start_auto(session_dir, "   ", cwd=project)
    with pytest.raises(goal.GoalError):
        goal.start_auto(session_dir, "goal", cwd=tmp_path / "missing")


def test_auto_records_pending_then_adopts_contract_and_continues(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    session_dir = tmp_path / "session"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    pending = goal.advance(session_dir)
    assert pending["action"] == "continue" and "contract pending" in pending["detail"].lower()
    state = goal.status(session_dir)
    assert state["stops"] == 1 and state["contract_pending"] is True
    assert _ledger(session_dir)[-1]["decision"] == "contract_pending"

    _write_contract(project, objective="raise the score", target=5.0)
    adopted = goal.advance(session_dir)
    assert adopted["action"] == "continue" and "baseline" in adopted["detail"].lower()
    state = goal.status(session_dir)
    assert state["mode"] == "auto" and state["contract_pending"] is False
    assert state["baseline"]["metric"] == 1.0
    assert state["best"]["metric"] == 1.0
    assert any(row["decision"] == "baseline" for row in _ledger(session_dir))

    (project / "artifact.txt").write_text("5.0", encoding="utf-8")
    achieved = goal.advance(session_dir)
    assert achieved["action"] == "achieved"
    state = goal.status(session_dir)
    assert state["achieved"] is True and state["best"]["metric"] == 5.0


def test_main_agent_contract_changes_are_restored_after_freeze(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    session_dir = tmp_path / "session"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    assert goal.advance(session_dir)["action"] == "continue"
    _write_contract(project, objective="raise the score", target=5.0)
    assert goal.advance(session_dir)["action"] == "continue"
    state = goal.status(session_dir)
    assert state["mode"] == "auto" and state["spec"]["success"]["target"] == 5.0

    _write_contract(project, objective="raise the score", target=9.0, scale=2.0)
    decision = goal.advance(session_dir)
    assert decision["action"] == "continue"
    state = goal.status(session_dir)
    assert state["spec"]["success"]["target"] == 5.0
    assert state["active"] is True
    assert state["last_contract_restore"]["paths"]
    assert json.loads((project / "goal" / "spec.json").read_text(encoding="utf-8"))["success"]["target"] == 5.0
    assert "value * 1.0" in (project / "goal" / "evaluate.py").read_text(encoding="utf-8")


def test_reviewer_can_update_contract_after_freeze(isolated_home, tmp_path):
    from fake_providers import FakeChat

    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    session_dir = tmp_path / "session"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    goal.advance(session_dir)
    _write_contract(project, objective="raise the score", target=5.0)
    goal.advance(session_dir)
    reviewer = FakeChat([{"content": json.dumps({
        "verdict": "steer", "reason": "target too easy", "advice": "Raise the target.",
        "contract": {"target": 10.0}})},
    ])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        state = goal.status(session_dir)
        state["spec"]["review"]["every"] = 1
        goal.write(session_dir, state)
        decision = goal.advance(session_dir)
        assert decision["action"] == "continue"
        state = goal.status(session_dir)
        assert state["spec"]["success"]["target"] == 10.0
        assert state["active"] is True
        manifest = json.loads((project / "goal" / "frozen.json").read_text(encoding="utf-8"))
        assert manifest["spec_hash"] == goal._spec_hash(state["spec"])
    finally:
        reviewer.close()


def test_start_auto_reuses_existing_contract_and_budget(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("2.0", encoding="utf-8")
    _write_contract(project, objective="reach five", target=5.0,
                    budget={"max_rounds": 2}, scale=2.0)
    session_dir = tmp_path / "session"
    state = goal.start_auto(session_dir, "reach five", cwd=project)
    assert state["version"] == 2 and state["best"]["metric"] == 4.0
    assert state["spec"]["budget"]["max_rounds"] == 2
    for _ in range(4):
        if goal.advance(session_dir)["action"] == "stopped":
            break
    state = goal.status(session_dir)
    assert state["stopped_reason"] == "max_rounds" and state["active"] is False


def test_cli_goal_run_auto_starts_immediately_without_setup(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="reach five", target=5.0, budget={"max_rounds": 1})
    main = FakeResponses([[say("working")]])
    try:
        session.save_setting("api_base", main.url)
        session.set_trust(project, True)
        rc = cli.main(["goal", "run", "--auto", "reach five", "--cwd", str(project), "--json"])
        assert rc == 3
    finally:
        main.close()
