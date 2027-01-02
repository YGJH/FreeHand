"""/goal --auto starts immediately and lets the model create or update the contract while working."""
from __future__ import annotations

import hashlib
import json
import sys
import time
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
        "budget": budget or {"max_rounds": 5},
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
    assert state["stops"] == 2
    assert state["baseline"]["metric"] == 1.0
    assert state["best"]["metric"] == 1.0
    assert any(row["decision"] == "baseline" for row in _ledger(session_dir))

    (project / "artifact.txt").write_text("5.0", encoding="utf-8")
    achieved = goal.advance(session_dir)
    assert achieved["action"] == "achieved"
    state = goal.status(session_dir)
    assert state["achieved"] is True and state["best"]["metric"] == 5.0


def test_adoption_resets_round_clock_so_setup_time_is_not_counted(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    session_dir = tmp_path / "session"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    goal.advance(session_dir)
    _write_contract(project, objective="raise the score", target=5.0)

    early = time.time() - 2000.0
    raw = json.loads((session_dir / ".state" / "goal.json").read_text(encoding="utf-8"))
    raw["created"] = early
    raw["last_round_at"] = early
    (session_dir / ".state" / "goal.json").write_text(json.dumps(raw), encoding="utf-8")

    goal.advance(session_dir)
    state = goal.status(session_dir)
    assert state["mode"] == "auto"

    (project / "artifact.txt").write_text("2.0", encoding="utf-8")
    goal.advance(session_dir)
    record = [row for row in _ledger(session_dir) if row["decision"] in ("keep", "discard")][-1]
    assert record["elapsed_s"] < 60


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
    assert state["version"] == 2 and state["mode"] == "auto" and state["best"]["metric"] == 4.0
    assert state["spec"]["budget"]["max_rounds"] == 2
    for _ in range(4):
        if goal.advance(session_dir)["action"] == "stopped":
            break
    state = goal.status(session_dir)
    assert state["stopped_reason"] == "max_rounds" and state["active"] is False


def test_start_auto_rejects_unbounded_existing_contract_and_shows_error(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=5.0, budget={})
    spec = json.loads((project / "goal" / "spec.json").read_text(encoding="utf-8"))
    spec["autonomy"] = {"until_achieved": True, "needs_human_pauses": False, "ignore_budgets": True}
    spec["budget"] = {}
    (project / "goal" / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    session_dir = tmp_path / "session"
    state = goal.start_auto(session_dir, "raise the score", cwd=project)
    assert state["mode"] == "setup"
    assert "ignores budgets" in state["last_error"]
    goal.advance(session_dir)
    state = goal.status(session_dir)
    assert state["mode"] == "setup" and state["contract_pending"] is True
    text = goal.continuation(state)
    assert "Contract pending:" in text and "ignore_budgets" in text


def test_apply_runtime_budget_limits_goal_turn_and_restores(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=5.0,
                    budget={"max_rounds": 5, "max_cost_usd": 3.0, "max_wall_clock_s": 100})
    session_dir = tmp_path / "session"
    goal.start_auto(session_dir, "raise the score", cwd=project)

    class FakeAgent:
        cfg = {"goal_round_seconds": 1800, "max_cost_usd": None}
        meta = {"cost_usd": 1.0}

    agent = FakeAgent()
    goal.apply_runtime_budget(agent, session_dir)
    assert agent.cfg["max_cost_usd"] == 3.0
    assert agent.cfg["goal_round_seconds"] <= 100
    state = goal.status(session_dir)
    state["active"] = False
    goal.write(session_dir, state)
    goal.apply_runtime_budget(agent, session_dir)
    assert agent.cfg["max_cost_usd"] is None
    assert agent.cfg["goal_round_seconds"] == 1800


def test_auto_first_round_triggers_early_review_when_interval_is_long(isolated_home, tmp_path):
    from fake_providers import FakeChat

    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=5.0,
                    budget={"max_rounds": 5})
    spec = json.loads((project / "goal" / "spec.json").read_text(encoding="utf-8"))
    spec["review"] = {"every": 10, "allow_achieved": False, "stall_rounds": None}
    (project / "goal" / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    reviewer = FakeChat([{"content": json.dumps({"verdict": "steer", "reason": "start",
                                                 "advice": "Inspect the bottleneck."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir = tmp_path / "session"
        goal.start_auto(session_dir, "raise the score", cwd=project)
        decision = goal.advance(session_dir)
        assert decision["action"] == "continue"
        assert len(reviewer.requests) == 1
        assert goal.status(session_dir)["review_audit"][-1]["trigger"] == "first"
    finally:
        reviewer.close()


def test_setup_pending_round_triggers_first_review_and_shows_advice(isolated_home, tmp_path):
    from fake_providers import FakeChat

    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=5.0,
                    budget={"max_rounds": 5})
    spec = json.loads((project / "goal" / "spec.json").read_text(encoding="utf-8"))
    spec["autonomy"]["ignore_budgets"] = True
    spec["review"] = {"every": 10, "allow_achieved": False, "stall_rounds": None}
    (project / "goal" / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    reviewer = FakeChat([{"content": json.dumps({"verdict": "steer", "reason": "contract pending",
                                                 "advice": "Set ignore_budgets false and add budgets."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        session_dir = tmp_path / "session"
        state = goal.start_auto(session_dir, "raise the score", cwd=project)
        assert state["mode"] == "setup" and state["contract_pending"] is True
        decision = goal.advance(session_dir)
        assert decision["action"] == "continue"
        assert len(reviewer.requests) == 1
        audit = goal.status(session_dir)["review_audit"]
        assert audit[-1]["trigger"] == "first"
        assert "Set ignore_budgets false and add budgets." in decision["message"]
        goal.advance(session_dir)
        assert len(reviewer.requests) == 1
    finally:
        reviewer.close()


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


def test_setup_contract_edit_cannot_bypass_budget_rule(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=5.0)
    spec_path = project / "goal" / "spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["autonomy"]["ignore_budgets"] = True
    spec["budget"] = {}
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    session_dir = tmp_path / "session"
    state = goal.start_auto(session_dir, "raise the score", cwd=project)
    assert state["mode"] == "setup" and "ignores budgets" in state["last_error"]

    spec["objective"] = "raise the score twice"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    decision = goal.advance(session_dir)
    assert decision["action"] == "continue"
    state = goal.status(session_dir)
    assert state["mode"] == "setup" and state["contract_pending"] is True
    assert "ignores budgets" in state["last_error"]

    spec["autonomy"]["ignore_budgets"] = False
    spec["budget"] = {"max_rounds": 2}
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    goal.advance(session_dir)
    state = goal.status(session_dir)
    assert state["mode"] == "auto" and state["contract_pending"] is False


def test_initial_message_shows_pending_contract_error(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=5.0)
    spec_path = project / "goal" / "spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["budget"] = {}
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    session_dir = tmp_path / "session"
    state = goal.start_auto(session_dir, "raise the score", cwd=project)
    assert state["mode"] == "setup" and "no finite budget" in state["last_error"]
    message = goal.initial_message("raise the score", state)
    assert message.startswith("Goal: raise the score\nContract pending: ")
    assert "no finite budget" in message


def test_auto_adoption_round_verifies_and_min_delta_keep_is_not_tampering(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("3.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=10.0)
    spec_path = project / "goal" / "spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["success"]["min_delta"] = 1.0
    spec["budget"] = {}
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    session_dir = tmp_path / "session"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    assert goal.status(session_dir)["mode"] == "setup"
    spec["budget"] = {"max_rounds": 10}
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    adopted = goal.advance(session_dir)
    assert "baseline" in adopted["detail"].lower()
    assert goal.status(session_dir)["contract_adopted_round"] == 1
    # A gain exactly equal to min_delta counts as keep and must verify without looking tampered.
    (project / "artifact.txt").write_text("4.0", encoding="utf-8")
    goal.advance(session_dir)
    (project / "artifact.txt").write_text("6.0", encoding="utf-8")
    goal.advance(session_dir)
    report = goal.verify(session_dir)
    assert report["ok"] is True, report.get("issues")
    assert [row["attempt"] for row in _ledger(session_dir)] == ["000", "002", "003"]


def test_attempt_sort_key_orders_numerically_past_999():
    names = ["1000", "999", "101", "000"]
    ordered = sorted((Path(name) for name in names), key=goal._attempt_sort_key)
    assert [path.name for path in ordered] == ["000", "101", "999", "1000"]


def test_failed_ask_does_not_count_as_review_or_set_ask_round(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=5.0)
    session_dir = tmp_path / "failed-ask"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    goal.advance(session_dir)
    goal.advance(session_dir)
    monkeypatch.setattr(goal, "_review_v2",
                        lambda *args, **kwargs: {"ok": False, "error": "reviewer down"})
    result = goal.ask_reviewer(session_dir, "which direction?")
    assert result["ok"] is False and "reviewer down" in result["error"]
    state = goal.status(session_dir)
    assert state["reviews"] == 0 and state.get("last_ask_round") is None
    assert state["reviewer_failures"] == 1


def test_state_summary_reports_remaining_cost_from_usage_snapshot(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=5.0, budget={"max_cost_usd": 5.0})
    session_dir = tmp_path / "summary"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    goal.advance(session_dir)
    goal.advance(session_dir)
    state = goal.read(session_dir)
    state["usage_total"] = {"cost_usd": 1.25, "cost_known": True}
    text = goal._state_summary(state, None, include_reviews=False)
    assert "$3.75 cost left" in text


def test_round_rerun_after_crash_before_state_save_replaces_ledger_row(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=10.0)
    session_dir = tmp_path / "session"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    goal.advance(session_dir)                      # adopt: baseline, stops=1
    (project / "artifact.txt").write_text("3.0", encoding="utf-8")
    goal.advance(session_dir)                      # attempt 002, stops=2
    before = (session_dir / ".state" / "goal.json").read_text(encoding="utf-8")
    (project / "artifact.txt").write_text("4.0", encoding="utf-8")
    goal.advance(session_dir)                      # attempt 003 written, state saved
    # Simulate a crash after the ledger append and before the state save: the round re-runs.
    (session_dir / ".state" / "goal.json").write_text(before, encoding="utf-8")
    (project / "artifact.txt").write_text("5.0", encoding="utf-8")
    goal.advance(session_dir)
    rows = _ledger(session_dir)
    ids = [row["attempt"] for row in rows]
    assert ids == sorted(set(ids))
    assert ids[-1] == "003"
    assert rows[-1]["metric"] == 5.0
    report = goal.verify(session_dir)
    assert report["ok"] is True, report.get("issues")


def test_start_auto_reuse_baseline_copy_verifies(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("2.0", encoding="utf-8")
    _write_contract(project, objective="reach five", target=5.0, budget={"max_rounds": 2}, scale=2.0)
    session_dir = tmp_path / "session"
    state = goal.start_auto(session_dir, "reach five", cwd=project)
    assert state["mode"] == "auto"
    report = goal.verify(session_dir)
    assert report["ok"] is True, report.get("issues")


def test_failed_review_does_not_consume_first_review_cadence(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    _write_contract(project, objective="raise the score", target=5.0, budget={"max_cost_usd": 5.0})
    session_dir = tmp_path / "retry-review"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    session.save_setting("goal_review_every", 4)
    calls: list[int] = []

    def fake(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return {"ok": False, "error": "HTTP 429 subscription sharing"}
        return {"ok": True, "verdict": "steer", "reason": "x", "advice": "try A", "cost_usd": 0.0}

    monkeypatch.setattr(goal, "_review_v2", fake)
    first = goal.advance(session_dir)
    assert "HTTP 429" in first.get("detail", "")
    state = goal.status(session_dir)
    assert state["reviewer_failures"] == 1 and state["reviews"] == 0
    assert state.get("last_review_round") in (None, 0)
    goal.advance(session_dir)
    state = goal.status(session_dir)
    assert len(calls) == 2 and state["reviews"] == 1
    assert state["advice"]["text"] == "try A"


def test_verify_accepts_setup_pending_rows_before_adoption(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    session_dir = tmp_path / "session"
    goal.start_auto(session_dir, "raise the score", cwd=project)
    assert goal.advance(session_dir)["action"] == "continue"
    _write_contract(project, objective="raise the score", target=5.0)
    assert goal.advance(session_dir)["action"] == "continue"
    (project / "artifact.txt").write_text("2.0", encoding="utf-8")
    goal.advance(session_dir)
    report = goal.verify(session_dir)
    assert report["ok"], report["issues"]
