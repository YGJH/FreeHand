"""Goal mode uses a short goal system prompt, while normal sessions keep prompt.md."""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

from fakes import FakeResponses, say
from repl_driver import wait_until
from test_goal_auto_setup import _write_contract
from freehand import goal, goal_runner, session


def test_goal_system_prompt_is_short_and_switches_preserving_notes(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    normal = session.create(project, interactive=True, web=True)
    normal_text = (normal / "prompt.md").read_text(encoding="utf-8")
    assert "Nothing else is decided for you" in normal_text
    assert "Goal mode:" not in normal_text

    goal_session = session.create(project, interactive=False, prompt_mode="goal")
    goal_text = (goal_session / "prompt.md").read_text(encoding="utf-8")
    assert "Goal mode:" in goal_text
    assert "Nothing else is decided for you" not in goal_text
    assert len(goal_text) < len(normal_text)

    # Existing session notes (web display, interactive, subagent) stay after switching modes.
    session.set_goal_prompt(normal, True)
    switched = (normal / "prompt.md").read_text(encoding="utf-8")
    assert "Goal mode:" in switched and "Displaying images" in switched
    assert "interactive session with a person" in switched
    assert "Sub-agents:" in switched

    session.set_goal_prompt(normal, False)
    restored = (normal / "prompt.md").read_text(encoding="utf-8")
    assert "Nothing else is decided for you" in restored and "Goal mode:" not in restored
    assert "Displaying images" in restored and "interactive session with a person" in restored


def test_runner_worker_delegate_requests_goal_prompt():
    cfg = SimpleNamespace(freehand_argv=["freehand"], max_turns=40, attempt_cost_usd=0.5,
                          attempt_timeout=900.0, env_inherit="core", model=None, effort=None,
                          provider=None, api_base=None, api_key_env=None, service=None)
    runner = object.__new__(goal_runner.GoalRunner)
    runner.cfg = cfg
    argv = goal_runner.GoalRunner._delegate_argv(runner, Path("/work"), Path("/brief.md"))
    assert "--prompt-mode" in argv
    assert argv[argv.index("--prompt-mode") + 1] == "goal"


def test_terminal_goal_auto_uses_goal_prompt_and_restores_normal(isolated_home, tmp_path):
    from prompt_toolkit.output import DummyOutput
    from rich.console import Console
    from freehand import ui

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
    try:
        session.save_setting("api_base", main.url)
        d = session.create(project, interactive=True)
        app = ui.Interactive(d, project, pt_output=DummyOutput(),
                             console=Console(file=io.StringIO(), width=120))
        assert app.handle("/goal --auto reach five") is None
        wait_until(lambda: (goal.status(d) or {}).get("achieved") is True and not app.busy,
                   what="terminal goal achieved")
        first = main.requests[0]
        instructions = str(first.get("instructions") or "")
        assert "Goal mode:" in instructions
        assert "Nothing else is decided for you" not in instructions
        restored = (d / "prompt.md").read_text(encoding="utf-8")
        assert "Nothing else is decided for you" in restored
        assert "Goal mode:" not in restored
        assert "Goal mode:" not in app.agent.prompt
    finally:
        main.close()


def test_goal_mode_enables_rolling_compaction_unless_configured(isolated_home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    normal = session.create(project, interactive=True)
    assert "compaction" not in json.loads((normal / "config.json").read_text())

    session.set_goal_prompt(normal, True)
    cfg = json.loads((normal / "config.json").read_text())
    assert cfg["compaction"]["enabled"] is True and cfg["compaction"]["threshold_tokens"] == 150000
    assert cfg["tool_output_max_chars"] == 2048
    session.set_goal_prompt(normal, False)
    cfg = json.loads((normal / "config.json").read_text())
    assert cfg["compaction"]["enabled"] is False and cfg["compaction"]["threshold_tokens"] is None
    assert cfg["tool_output_max_chars"] == 8192

    goal_session = session.create(project, interactive=False, prompt_mode="goal")
    cfg = json.loads((goal_session / "config.json").read_text())
    assert cfg["compaction"]["enabled"] is True and cfg["compaction"]["threshold_tokens"] == 150000
    assert cfg["tool_output_max_chars"] == 2048

    session.save_setting("compaction", {"enabled": False, "threshold_tokens": 50000})
    explicit = session.create(project, interactive=False, prompt_mode="goal")
    cfg = json.loads((explicit / "config.json").read_text())
    assert cfg["compaction"] == {"enabled": False, "threshold_tokens": 50000}
