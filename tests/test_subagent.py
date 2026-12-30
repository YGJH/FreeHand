"""`freehand delegate`: a child is a fresh headless session with only its brief, its own trace, and explicit limits."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from pathlib import Path

from fake_providers import FakeChat
from fakes import FakeResponses, call, say
from freehand import cli, session, subagent


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout


def repo(cwd: Path) -> Path:
    cwd.mkdir(parents=True, exist_ok=True)
    git(cwd, "init", "-q")
    git(cwd, "symbolic-ref", "HEAD", "refs/heads/main")
    (cwd / "a.txt").write_text("one\n")
    git(cwd, "add", ".")
    git(cwd, "commit", "-q", "-m", "initial")
    return cwd


def test_delegate_runs_a_fresh_session_with_only_its_brief(tmp_path, isolated_home, monkeypatch, capsys):
    project = tmp_path / "project"
    project.mkdir()
    srv = FakeResponses([[call("bash", 1, command="printf child > child.txt")], [say("Child report.")]])
    parent = session.create(project, interactive=True)
    (parent / "transcript.json").write_text(json.dumps({"items": [
        {"role": "user", "content": [{"type": "input_text", "text": "PARENT_TRANSCRIPT_SECRET"}]}]}))
    monkeypatch.chdir(project)
    monkeypatch.setenv("FREEHAND_SESSION", str(parent))
    monkeypatch.setattr(sys, "stdin", io.StringIO("Do the child job. BRIEF_MARKER"))
    try:
        session.save_setting("api_base", srv.url)
        rc = cli.main(["delegate", "--workdir", str(project), "--model", "fake"])
        out, err = capsys.readouterr()
    finally:
        srv.close()
    assert rc == 0 and "Child report." in out
    assert "session " in err and "fake" in err
    assert (project / "child.txt").read_text() == "child"
    first = json.dumps(srv.requests[0])
    assert "BRIEF_MARKER" in first and "You are a sub-agent for a delegated task." in first
    assert "PARENT_TRANSCRIPT_SECRET" not in first
    children = [d for d in session.sessions_dir().iterdir() if d.name != parent.name]
    assert len(children) == 1
    info = json.loads((children[0] / "session.json").read_text())
    assert info["parent"] == parent.name and info["cwd"] == str(project.resolve())
    assert session.SUBAGENT_NOTE not in (children[0] / "prompt.md").read_text()


def test_delegate_routes_the_child_to_another_provider_and_model(tmp_path, isolated_home, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    chat = FakeChat([{"content": "from deepseek"}])
    monkeypatch.chdir(project)
    try:
        result = subagent.run_delegate(
            "Say hi", workdir=str(project), provider="openai-chat", api_base=chat.url,
            api_key_env="DEEPSEEK_API_KEY", model="deepseek-v4.1-flash")
    finally:
        chat.close()
    assert result["ok"] is True and result["summary"] == "from deepseek"
    assert result["model"] == "deepseek-v4.1-flash" and result["status"] == "replied"
    assert chat.requests[0]["model"] == "deepseek-v4.1-flash"
    child = session.find(result["session"])
    assert child is not None
    cfg = json.loads((child / "config.json").read_text())
    assert cfg["provider"] == "openai-chat" and cfg["model"] == "deepseek-v4.1-flash"
    assert cfg["api_base"] == chat.url


def test_delegate_worktree_keeps_the_main_checkout_unchanged(tmp_path, isolated_home, monkeypatch):
    project = repo(tmp_path / "project")
    srv = FakeResponses([[call("bash", 1, command="printf 'two\\n' > a.txt")], [say("updated")]])
    monkeypatch.chdir(project)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project, True)
        result = subagent.run_delegate("change a.txt", worktree=True, branch="subagent-test", model="fake")
    finally:
        srv.close()
    assert result["ok"] is True and result["worktree"]["branch"] == "subagent-test"
    tree = Path(result["worktree"]["path"])
    assert (project / "a.txt").read_text() == "one\n"
    assert (tree / "a.txt").read_text() == "two\n"
    child = session.find(result["session"])
    assert child is not None
    info = json.loads((child / "session.json").read_text())
    assert info["project"] == str(project.resolve()) and info["cwd"] == str(tree.resolve())


def test_delegate_max_turns_stops_the_child_and_returns_failure(tmp_path, isolated_home, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    srv = FakeResponses([[call("bash", 1, command="true")], [say("never reached")]])
    monkeypatch.chdir(project)
    try:
        session.save_setting("api_base", srv.url)
        result = subagent.run_delegate("work", workdir=str(project), model="fake", max_turns=1)
    finally:
        srv.close()
    assert result["ok"] is False and result["exit_code"] == 1
    assert result["status"] == "stopped_max_turns" and "max_turns=1" in result["summary"]
    assert len(srv.requests) == 1


def test_delegate_timeout_interrupts_the_child_and_reports_it(tmp_path, isolated_home, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    srv = FakeResponses([[call("bash", 1, command="sleep 30")], [say("late")]])
    monkeypatch.chdir(project)
    started = time.monotonic()
    try:
        session.save_setting("api_base", srv.url)
        result = subagent.run_delegate("wait", workdir=str(project), model="fake", timeout=1)
    finally:
        srv.close()
    assert result["ok"] is False and result["status"] == "timeout" and result["exit_code"] == 124
    assert "timed out" in result["summary"] and result["session"]
    assert time.monotonic() - started < 15


def test_delegate_depth_limit_refuses_nested_delegation_and_hides_the_note(tmp_path, isolated_home, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("FREEHAND_SUBAGENT_DEPTH", "1")
    result = subagent.run_delegate("nested", workdir=str(project))
    assert result["exit_code"] == 2 and "depth limit" in result["summary"]
    assert not session.subagents_available()
    made = session.create(project, interactive=False)
    assert session.SUBAGENT_NOTE not in (made / "prompt.md").read_text()
    session.save_setting("subagent_max_depth", 2)
    assert session.subagents_available()
    deeper = session.create(project, interactive=False)
    assert session.SUBAGENT_NOTE in (deeper / "prompt.md").read_text()


def test_delegate_env_inherit_core_hides_parent_secrets(tmp_path, isolated_home, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    srv = FakeResponses([
        [call("bash", 1, command="printf '%s' \"${PARENT_SECRET_TOKEN:-missing}\" > seen.txt; "
                                 "printf '%s' \"$PATH\" > path.txt")],
        [say("checked")],
    ])
    monkeypatch.chdir(project)
    monkeypatch.setenv("PARENT_SECRET_TOKEN", "very-secret")
    try:
        session.save_setting("api_base", srv.url)
        result = subagent.run_delegate("check env", workdir=str(project), model="fake", env_inherit="core")
    finally:
        srv.close()
    assert result["ok"] is True
    assert (project / "seen.txt").read_text() == "missing"
    assert (project / "path.txt").read_text().strip()


def test_delegate_resume_continues_the_child_session(tmp_path, isolated_home, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    srv = FakeResponses([[say("noted 42")], [say("memo is 42")]])
    monkeypatch.chdir(project)
    try:
        session.save_setting("api_base", srv.url)
        first = subagent.run_delegate("Remember memo 42.", workdir=str(project), model="fake")
        second = subagent.run_delegate("What is the memo?", resume=first["session"])
    finally:
        srv.close()
    assert first["ok"] and second["ok"]
    assert second["session"] == first["session"] and second["summary"] == "memo is 42"
    assert "noted 42" in json.dumps(srv.requests[1]["input"])


def test_delegate_json_result_and_argument_errors(tmp_path, isolated_home, capsys):
    missing = tmp_path / "missing"
    rc = cli.main(["delegate", "--json", "--workdir", str(missing), "do it"])
    out, _ = capsys.readouterr()
    result = json.loads(out)
    assert rc == 2 and result["ok"] is False and "does not exist" in result["summary"]
    assert cli.main(["delegate", "brief", "--branch", "x"]) == 2
    assert "only applies with --worktree" in capsys.readouterr().err
    assert cli.main(["delegate", "brief", "--resume", "nope"]) == 2
    assert "No single session" in capsys.readouterr().err


def test_delegate_prompt_note_advertises_the_command_and_help_lists_options(tmp_path, isolated_home):
    made = session.create(tmp_path, interactive=False)
    assert session.SUBAGENT_NOTE in (made / "prompt.md").read_text()
    assert "freehand delegate" in session.SUBAGENT_NOTE


def test_delegate_refuses_a_second_running_copy_of_the_same_brief(tmp_path, isolated_home, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    parent = session.create(project, interactive=True)
    monkeypatch.chdir(project)
    monkeypatch.setenv("FREEHAND_SESSION", str(parent))
    key = subagent._brief_key("Do the thing.", project.resolve())
    folder = parent / ".state" / "delegates"
    folder.mkdir(parents=True)
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        entry = {"key": key, "session": "20260101-000000-abcdef", "pid": live.pid, "started": time.time(),
                 "cwd": str(project.resolve())}
        (folder / "existing.json").write_text(json.dumps(entry))
        result = subagent.run_delegate("Do the thing.", workdir=str(project), model="fake")
        assert result["ok"] is False and result["status"] == "duplicate" and result["exit_code"] == 2
        assert "already running" in result["summary"] and "20260101-000000-abcdef" in result["summary"]
        assert result["session"] == "20260101-000000-abcdef"
        # A different brief still runs, and a finished entry is cleaned up.
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        stale = dict(entry, key=subagent._brief_key("Other brief.", project.resolve()), pid=dead.pid)
        (folder / "stale.json").write_text(json.dumps(stale))
        srv = FakeResponses([[say("Child report.")]])
        try:
            session.save_setting("api_base", srv.url)
            second = subagent.run_delegate("Other brief.", workdir=str(project), model="fake")
        finally:
            srv.close()
        assert second["ok"] is True and "Child report." in second["summary"]
        remaining = sorted(path.name for path in folder.glob("*.json"))
        assert remaining == ["existing.json"] and not list(folder.glob(f"{second['session']}-*.json"))
    finally:
        live.kill()
        live.wait()
