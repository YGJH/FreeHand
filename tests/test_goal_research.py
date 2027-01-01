"""Goal research inbox: provider config, ingestion, producer command, delivery and audit."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from fake_providers import FakeChat
from test_goal_auto_setup import _ledger, _write_contract
from freehand import cli, goal, goal_research, session


def _project(tmp_path: Path, name: str = "project") -> Path:
    project = tmp_path / name
    project.mkdir(parents=True, exist_ok=True)
    (project / "artifact.txt").write_text("1.0", encoding="utf-8")
    return project


def _record(project: Path, name: str = "a", source: str = "kaggle:test",
            summary: str = "A new finding", **extra) -> dict:
    evidence = project / "research" / "evidence" / f"{name}.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(json.dumps({"name": name}), encoding="utf-8")
    return {"source": source, "summary": summary,
            "evidence": f"research/evidence/{name}.json", **extra}


def _append_inbox(project: Path, records: list[dict]) -> Path:
    path = project / "research" / "inbox.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")
    return path


def _spec_with_research(project: Path, research: dict, *, review: dict | None = None,
                        target: float | None = 5.0) -> Path:
    _write_contract(project, objective="raise the score", target=target)
    path = project / "goal" / "spec.json"
    spec = json.loads(path.read_text(encoding="utf-8"))
    spec["research"] = research
    if review is not None:
        spec["review"] = review
    path.write_text(json.dumps(spec, indent=1), encoding="utf-8")
    return path


def _start(tmp_path: Path, project: Path, research: dict, *, review: dict | None = None) -> Path:
    spec_path = _spec_with_research(project, research, review=review)
    session_dir = tmp_path / "session"
    (session_dir / ".state").mkdir(parents=True, exist_ok=True)
    goal.start_spec(session_dir, spec_path, cwd=project)
    return session_dir


# ---- config --------------------------------------------------------------------------------------------------

def test_load_spec_omits_research_when_absent_and_normalizes_when_present(tmp_path):
    project = _project(tmp_path)
    _write_contract(project)
    spec = goal.load_spec(project / "goal" / "spec.json", project)
    assert "research" not in spec
    path = project / "goal" / "spec.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["research"] = {"inbox": "research/inbox.jsonl"}
    path.write_text(json.dumps(raw), encoding="utf-8")
    spec = goal.load_spec(path, project)
    assert spec["research"]["inbox"] == "research/inbox.jsonl"
    assert spec["research"]["every_rounds"] == 4
    assert spec["research"]["every_seconds"] is None
    assert spec["research"]["command"] is None


@pytest.mark.parametrize("research", [
    {},
    {"inbox": "../escape.jsonl"},
    {"inbox": "other/inbox.jsonl"},
    {"inbox": "research/status.json"},
    {"command": "python3 goal/research.py"},
    {"command": []},
    {"inbox": "research/inbox.jsonl", "allow_command": True},
    {"inbox": "research/inbox.jsonl", "every_rounds": 0},
    {"inbox": "research/inbox.jsonl", "max_output_chars": 10},
])
def test_research_config_rejects_bad_shapes(tmp_path, research):
    project = _project(tmp_path)
    with pytest.raises(goal_research.ResearchError):
        goal_research.normalize_config(research, project)


def test_research_config_rejects_symlink_inbox(tmp_path):
    project = _project(tmp_path)
    real = project / "research" / "real.jsonl"
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text("", encoding="utf-8")
    (project / "research" / "inbox.jsonl").symlink_to(real)
    with pytest.raises(goal_research.ResearchError):
        goal_research.normalize_config({"inbox": "research/inbox.jsonl"}, project)


# ---- ingestion -----------------------------------------------------------------------------------------------

def test_inbox_ingests_incrementally_dedups_and_waits_for_complete_lines(tmp_path):
    project = _project(tmp_path)
    config = goal_research.normalize_config({"inbox": "research/inbox.jsonl"}, project)
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    path = project / "research" / "inbox.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    first = _record(project, "a")
    second = _record(project, "b", summary="Second finding")
    path.write_text(json.dumps(first) + "\n" + json.dumps(second), encoding="utf-8")

    result = goal_research.ingest_inbox(session_dir, project, config)
    assert result["accepted"] == 1 and result["duplicates"] == 0
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n")
    result = goal_research.ingest_inbox(session_dir, project, config)
    assert result["accepted"] == 1
    result = goal_research.ingest_inbox(session_dir, project, config)
    assert result["accepted"] == 0 and result["duplicates"] == 0

    _append_inbox(project, [first])
    result = goal_research.ingest_inbox(session_dir, project, config)
    assert result["accepted"] == 0 and result["duplicates"] == 1

    same_content = dict(first, revision="v2", summary="A new finding")
    _append_inbox(project, [same_content])
    result = goal_research.ingest_inbox(session_dir, project, config)
    assert result["accepted"] == 0 and result["duplicates"] == 1

    state = goal_research.load_state(session_dir)
    assert state["generation"] == 2 and state["accepted"] == 2
    item = goal_research.read_item(session_dir, 1)
    assert item["id"] == "R000001" and item["source"] == "kaggle:test"
    assert item["evidence"]["sha256"]


def test_inbox_rotation_restarts_from_offset_zero(tmp_path):
    project = _project(tmp_path)
    config = goal_research.normalize_config({"inbox": "research/inbox.jsonl"}, project)
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    path = _append_inbox(project, [_record(project, "a")])
    assert goal_research.ingest_inbox(session_dir, project, config)["accepted"] == 1
    path.unlink()
    _append_inbox(project, [_record(project, "b", summary="Rotated finding")])
    result = goal_research.ingest_inbox(session_dir, project, config)
    assert result["accepted"] == 1


def test_finding_validation_rejects_missing_wrong_prefix_symlink_and_oversized(tmp_path):
    project = _project(tmp_path)
    config = goal_research.normalize_config({"inbox": "research/inbox.jsonl"}, project)
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    records: list[dict] = [{"source": "s", "summary": "missing file", "evidence": "research/evidence/none.json"}]
    outside = project / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    records.append({"source": "s", "summary": "wrong prefix", "evidence": "outside.json"})
    symlink = project / "research" / "evidence" / "link.json"
    symlink.parent.mkdir(parents=True, exist_ok=True)
    real = project / "research" / "evidence" / "real.json"
    real.write_text("{}", encoding="utf-8")
    symlink.symlink_to(real)
    records.append({"source": "s", "summary": "symlink", "evidence": "research/evidence/link.json"})
    big = project / "research" / "evidence" / "big.json"
    big.write_text("x" * (1024 * 1024 + 1), encoding="utf-8")
    records.append({"source": "s", "summary": "too large", "evidence": "research/evidence/big.json"})
    records.append({"source": "", "summary": "no source"})
    _append_inbox(project, records)
    result = goal_research.ingest_inbox(session_dir, project, config)
    assert result["accepted"] == 0 and result["rejected"] == 5
    assert goal_research.load_state(session_dir)["rejected"] == 5


# ---- producer command ----------------------------------------------------------------------------------------

def _producer(project: Path, body: str) -> None:
    path = project / "goal" / "research.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _producer_spec(project: Path, **extra) -> dict:
    config = {"command": ["python3", "goal/research.py"], **extra}
    return goal_research.normalize_config(config, project)


def test_producer_requires_matching_grant_and_answers_with_stdin_json(tmp_path):
    project = _project(tmp_path)
    seen = project / "research_seen.json"
    _producer(project, (
        "import json, sys\n"
        "from pathlib import Path\n"
        "payload = json.loads(sys.stdin.read())\n"
        f"Path({str(seen)!r}).write_text(json.dumps(payload), encoding='utf-8')\n"
        "print(json.dumps({'findings': [{'source': 'web:x', 'summary': 'New candidate'}]}))\n"
    ))
    config = _producer_spec(project)
    digest = goal_research.command_digest(project, config)
    assert digest and len(digest) == 64
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    state = {"stops": 3, "spec": {"objective": "raise score"}, "best": {"metric": 2.0}}

    denied = goal_research.run_command(session_dir, state, project, config, grant="0" * 64,
                                       trigger="manual", question="what changed?")
    assert not denied["ok"] and denied.get("denied") is True
    assert goal_research.load_state(session_dir)["generation"] == 0

    ok = goal_research.run_command(session_dir, state, project, config, grant=digest,
                                   trigger="manual", question="what changed?")
    assert ok["ok"] and ok["accepted"] == 1
    payload = json.loads(seen.read_text(encoding="utf-8"))
    assert payload == {"version": 1, "trigger": "manual", "question": "what changed?",
                       "round": 3, "objective": "raise score", "best_metric": 2.0}

    _producer(project, "print('[]')\n")
    changed = goal_research.command_digest(project, config)
    assert changed != digest
    stale = goal_research.run_command(session_dir, state, project, config, grant=digest,
                                      trigger="manual", question="again")
    assert not stale["ok"] and stale.get("denied") is True


def test_producer_timeout_backoff_and_single_flight(tmp_path):
    project = _project(tmp_path)
    _producer(project, "import time\ntime.sleep(5)\n")
    config = _producer_spec(project, timeout_s=0.3)
    digest = goal_research.command_digest(project, config)
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    state = {"stops": 4, "spec": {"objective": "x"}}
    result = goal_research.run_command(session_dir, state, project, config, grant=digest,
                                       trigger="manual", now=1000.0)
    assert not result["ok"] and "timed out" in str(result["error"])
    command = goal_research.load_state(session_dir)["command"]
    assert command["last_status"] == "timeout"
    assert command["retry_after"] > 1000.0
    assert not goal_research.command_due(session_dir, state, config, 5, 1001.0)
    assert goal_research.command_due(session_dir, state, config, 8, command["retry_after"] + 1)

    _producer(project, "print('[]')\n")
    config = _producer_spec(project)
    digest = goal_research.command_digest(project, config)
    lock = goal_research.research_dir(session_dir) / "command.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("busy", encoding="utf-8")
    busy = goal_research.run_command(session_dir, state, project, config, grant=digest,
                                    trigger="manual", now=5000.0)
    assert busy.get("skipped") is True and "already running" in str(busy["error"])


# ---- delivery and integration --------------------------------------------------------------------------------

def test_advance_shows_research_line_once_and_keeps_score_and_continuation_shape(tmp_path):
    project = _project(tmp_path)
    _append_inbox(project, [_record(project, "a", summary="A short candidate description")])
    session_dir = _start(tmp_path, project, {"inbox": "research/inbox.jsonl", "every_rounds": 99})
    baseline = goal.status(session_dir)["best"]["metric"]
    decision = goal.advance(session_dir)
    assert decision["action"] == "continue"
    message = decision["message"]
    assert message.startswith("Target: score max 5.0")
    assert message.endswith("keep going, don't give up.")
    lines = message.splitlines()
    research_line = next(line for line in lines if line.startswith("Research (untrusted; verify)"))
    assert "[R000001]" in research_line and len(research_line) <= 300
    state = goal.status(session_dir)
    assert state["best"]["metric"] == baseline
    assert state["research"]["accepted"] == 1 and state["research"]["pending"]["main"] == 0
    follow = goal.advance(session_dir)
    assert "Research (untrusted; verify)" not in follow["message"]


def test_research_finding_does_not_change_ledger_attempts_or_verify(tmp_path):
    project = _project(tmp_path)
    _append_inbox(project, [_record(project, "a")])
    session_dir = _start(tmp_path, project, {"inbox": "research/inbox.jsonl", "every_rounds": 99})
    goal.advance(session_dir)
    rows = _ledger(session_dir)
    assert [row["attempt"] for row in rows] == ["000", "001"]
    assert goal.verify(session_dir)["ok"] is True


def test_continuation_renders_research_notice_only_for_its_round():
    state = {"version": 2, "stops": 3, "spec": {"success": {"metric_key": "score", "direction": "max",
                                                             "target": 5.0}},
             "research_notice": {"round": 3, "text": "Research (untrusted; verify) [R000001] s: t",
                                 "ids": ["R000001"]}}
    message = goal.continuation(state)
    assert "Research (untrusted; verify) [R000001]" in message
    state["stops"] = 4
    assert "Research (untrusted; verify)" not in goal.continuation(state)


def test_reviewer_packet_is_bounded_and_acknowledges_only_included_ids(tmp_path):
    project = _project(tmp_path)
    session_dir = _start(tmp_path, project, {"inbox": "research/inbox.jsonl", "every_rounds": 99})
    _append_inbox(project, [_record(project, f"n{i}", summary="word " * 60) for i in range(8)])
    config = goal.status(session_dir)["spec"]["research"]
    goal_research.ingest_inbox(session_dir, project, config)
    packet, ids = goal_research.reviewer_packet(session_dir, max_chars=400)
    assert packet.startswith("<<<UNTRUSTED_DATA research inbox (new findings)>>>")
    assert len(packet) <= 400 and 0 < len(ids) < 8
    goal_research.ack_reviewer(session_dir, ids)
    state = goal_research.load_state(session_dir)
    assert state["reviewer_cursor"] == len(ids)
    rest, rest_ids = goal_research.reviewer_packet(session_dir, max_chars=400)
    assert rest_ids and rest_ids[0] not in ids


def test_failed_review_keeps_research_pending_and_success_acknowledges(isolated_home, tmp_path):
    project = _project(tmp_path)
    _append_inbox(project, [_record(project, "a")])
    session_dir = _start(tmp_path, project, {"inbox": "research/inbox.jsonl", "every_rounds": 99},
                         review={"every": 1, "allow_achieved": False, "stall_rounds": None})
    reviewer = FakeChat([{"content": "not json"}, {"content": json.dumps({
        "verdict": "steer", "reason": "go", "advice": "Try the candidate."})}])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        goal.advance(session_dir)
        assert goal_research.load_state(session_dir)["reviewer_cursor"] == 0
        goal.advance(session_dir)
        assert goal_research.load_state(session_dir)["reviewer_cursor"] == 1
        body = json.dumps(reviewer.requests[0])
        assert "research inbox (new findings)" in body and "R000001" in body
    finally:
        reviewer.close()


def test_cli_research_status_ingest_and_question(isolated_home, tmp_path, capsys):
    project = _project(tmp_path)
    seen = project / "asked.txt"
    _producer(project, (
        "import json, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        f"open({str(seen)!r}, 'w').write(payload.get('question') or '')\n"
        "print(json.dumps({'findings': [{'source': 's', 'summary': 'from command'}]}))\n"
    ))
    _append_inbox(project, [_record(project, "a")])
    spec_path = _spec_with_research(project, {"inbox": "research/inbox.jsonl",
                                              "command": ["python3", "goal/research.py"],
                                              "every_rounds": 99})
    session_dir = tmp_path / "session"
    (session_dir / ".state").mkdir(parents=True)
    goal.start_spec(session_dir, spec_path, cwd=project)
    goal.advance(session_dir)  # delivers the inbox finding

    rc = cli.main(["goal", "research", "--session", str(session_dir), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["research"]["accepted"] == 1
    digest = out["research"]["command"]["digest"]
    assert digest and out["research"]["command"]["allowed"] is False

    _append_inbox(project, [_record(project, "b", summary="second")])
    rc = cli.main(["goal", "research", "--session", str(session_dir), "--ingest", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["accepted"] == 1

    rc = cli.main(["goal", "research", "what changed?", "--session", str(session_dir), "--json"])
    assert rc != 0
    capsys.readouterr()

    rc = cli.main(["goal", "research", "what changed?", "--session", str(session_dir), "--json",
                   "--allow-research-command", "0" * 64])
    assert rc != 0
    capsys.readouterr()

    rc = cli.main(["goal", "research", "what changed?", "--session", str(session_dir), "--json",
                   "--allow-research-command", digest])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["ok"] is True and out["accepted"] >= 1
    assert seen.read_text(encoding="utf-8") == "what changed?"


def test_verify_reports_corrupted_research_sidecar(tmp_path):
    project = _project(tmp_path)
    session_dir = _start(tmp_path, project, {"inbox": "research/inbox.jsonl", "every_rounds": 99})
    _append_inbox(project, [_record(project, "a")])
    goal.advance(session_dir)
    assert goal.verify(session_dir)["ok"] is True
    item_path = goal_research.research_dir(session_dir) / "items" / "R000001.json"
    item = json.loads(item_path.read_text(encoding="utf-8"))
    item["summary"] = "tampered"
    item_path.write_text(json.dumps(item), encoding="utf-8")
    result = goal.verify(session_dir)
    assert not result["ok"]
    assert any("hash does not match" in issue for issue in result["issues"])


# ---- runner --------------------------------------------------------------------------------------------------

def test_runner_sync_ingests_research_and_delivers_packet_until_worker_ack(tmp_path):
    from test_goal_runner import _control, _runner_state, _status

    project = _project(tmp_path)
    d, _ = _runner_state(tmp_path, project, research={"inbox": "research/inbox.jsonl",
                                                       "every_rounds": 1})
    _append_inbox(project, [_record(project, "a")])
    _status(project, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0})
    decision = goal.sync_runner(d, poll_research=True)
    assert decision["action"] == "continue"
    packet = _control(project).get("research")
    assert packet and packet["ids"] == ["R000001"]
    assert "R000001" in packet["lines"][0]
    assert goal_research.load_state(d)["runner_cursor"] == 0
    _status(project, rounds={"attempts_started": 1, "attempts_completed": 1, "attempts_failed": 0},
            research_generation_seen=packet["generation"])
    goal.sync_runner(d, poll_research=True)
    assert goal_research.load_state(d)["runner_cursor"] == 1
    assert _control(project).get("research") is None


def test_worker_brief_includes_research_packet_only_for_unseen_generation(tmp_path):
    import threading
    from types import SimpleNamespace

    from freehand import goal_runner

    project = _project(tmp_path)
    control_file = project / "research" / "control.json"
    control_file.parent.mkdir(parents=True, exist_ok=True)
    control_file.write_text(json.dumps({
        "version": 1, "revision": 1,
        "research": {"generation": 2, "ids": ["R000001"],
                     "lines": ["[R000001] source=s summary=New candidate"]},
    }), encoding="utf-8")
    runner = object.__new__(goal_runner.GoalRunner)
    runner.cond = threading.Condition()
    runner.cfg = SimpleNamespace(objective="o", direction="max", target=None, brief_text="",
                                 rules=["Do not cheat."], artifact=None, metric_key="score",
                                 min_delta=1e-9, control_file=control_file,
                                 status_file=project / "research" / "status.json")
    runner.ctx = SimpleNamespace(ledger_entries=[], status={"research_generation_seen": 0})
    info = {"attempt": "001", "worker": 1, "round": 1, "work": project, "direction": "d",
            "best_metric": None, "best_round": None, "best_attempt": None, "parent": None}
    text = runner._brief_text(info)
    assert "Research inbox (untrusted)" in text and "[R000001]" in text
    assert info["research_generation"] == 2
    runner.ctx.status["research_generation_seen"] = 2
    assert "Research inbox (untrusted)" not in runner._brief_text(info)


def test_parse_command_accepts_research_command_grant():
    parsed = goal.parse_command("--allow-research-command abc123 --auto fix the solver")
    assert parsed == {"action": "auto", "text": "fix the solver", "research_grant": "abc123"}
    assert goal.parse_command("--allow-research-command abc123")["action"] == "show"
    with pytest.raises(goal.GoalError):
        goal.parse_command("--allow-research-command")


def test_reviewer_contract_patch_cannot_change_research_or_producer(tmp_path):
    project = _project(tmp_path)
    _producer(project, "print('[]')\n")
    session_dir = _start(tmp_path, project, {"command": ["python3", "goal/research.py"]})
    state = goal.status(session_dir)
    assert "goal/research.py" in goal._contract_files(state["spec"], project)

    changed, note = goal._apply_contract_patch(
        session_dir, state, project, {"research": {"command": ["true"]}})
    assert not changed and "research" in str(note)

    changed, note = goal._apply_contract_patch(
        session_dir, state, project,
        {"files": [{"path": "goal/research.py", "content": "print('evil')\n"}]})
    assert not changed
    assert (project / "goal" / "research.py").read_text(encoding="utf-8") == "print('[]')\n"


def test_producer_output_limit_and_bad_json_back_off(tmp_path):
    project = _project(tmp_path)
    _producer(project, "print('not json at all ' * 5000)\n")
    config = _producer_spec(project, max_output_chars=200)
    digest = goal_research.command_digest(project, config)
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    state = {"stops": 1, "spec": {"objective": "x"}}
    result = goal_research.run_command(session_dir, state, project, config, grant=digest,
                                       trigger="manual", now=100.0)
    assert not result["ok"] and "not JSON" in str(result["error"])
    command = goal_research.load_state(session_dir)["command"]
    assert command["failures"] == 1 and command["retry_after"] > 100.0
    assert goal_research.load_state(session_dir)["generation"] == 0


def test_achieved_round_does_not_poll_research(tmp_path):
    project = _project(tmp_path)
    _append_inbox(project, [_record(project, "a")])
    session_dir = _start(tmp_path, project, {"inbox": "research/inbox.jsonl", "every_rounds": 1})
    (project / "artifact.txt").write_text("5.0", encoding="utf-8")
    decision = goal.advance(session_dir)
    assert decision["action"] == "achieved"
    assert goal_research.load_state(session_dir)["generation"] == 0
    assert goal_research.load_state(session_dir)["accepted"] == 0


def test_new_research_invalidates_cached_ask(isolated_home, tmp_path):
    project = _project(tmp_path)
    session_dir = _start(tmp_path, project, {"inbox": "research/inbox.jsonl", "every_rounds": 99})
    reply = {"content": json.dumps({"verdict": "steer", "reason": "go", "advice": "Try it."})}
    reviewer = FakeChat([reply, reply])
    try:
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "reviewer-model", "auth": "none"})
        first = goal.ask_reviewer(session_dir, "what now?")
        again = goal.ask_reviewer(session_dir, "what now?")
        assert first["ok"] and again.get("cached") is True and len(reviewer.requests) == 1
        _append_inbox(project, [_record(project, "new", summary="Fresh research")])
        config = goal.status(session_dir)["spec"]["research"]
        goal_research.ingest_inbox(session_dir, project, config)
        fresh = goal.ask_reviewer(session_dir, "what now?")
        assert fresh["ok"] and not fresh.get("cached") and len(reviewer.requests) == 2
    finally:
        reviewer.close()
