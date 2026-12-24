"""A message typed while bash runs: the command moves to the background, the model answers at once, and its result
comes back into the same turn when the command ends."""
from __future__ import annotations

import json
import subprocess
import threading
import time

from fake_providers import FakeChat
from fakes import FakeResponses, call, load_runtime, make_session, say, transcript
import test_server as api
from repl_driver import wait_until as wait_for

client = api.client


def interactive_agent(tmp_path, url, **config):
    h = make_session(tmp_path, url, **config)
    agent = load_runtime(h).Agent(h)
    agent.start()
    agent.steerable = True
    return h, agent


def wait_until(predicate, timeout=5.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def submit_in_thread(agent, text):
    result = {}

    def run():
        try:
            result["value"] = agent.submit(text)
        except BaseException as exc:  # noqa: BLE001 -- checked by the test
            result["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def test_a_message_while_a_long_command_runs_is_answered_before_it_finishes(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="echo begun; sleep 1.5; echo finished")],
                         [say("Answer first.")], [say("Finished too.")]])
    try:
        h, agent = interactive_agent(tmp_path, srv.url)
        events: list[tuple[str, dict]] = []
        started = threading.Event()
        calls_at: list[float] = []

        def observe(kind, data):
            events.append((kind, data))
            if kind == "tool_start":
                started.set()
            if kind == "model_call":
                calls_at.append(time.monotonic())

        agent.observer = observe
        thread, result = submit_in_thread(agent, "run the long job")
        assert started.wait(5), "the command never started"
        asked = time.monotonic()
        agent.queue_message("what is the plan?")
        thread.join(10)
        assert not thread.is_alive() and "error" not in result, result
        assert result["value"][0] == "replied" and result["value"][1] == "Finished too."
    finally:
        srv.close()
    # The answer came while the command was still sleeping, and the finished result came back in the same turn.
    assert len(calls_at) == 3 and calls_at[1] - asked < 0.8 and calls_at[2] - asked > 1.2
    second = srv.requests[1]["input"]
    text = json.dumps(second)
    assert "what is the plan?" in text and "still running" in text and "background job 1" in text
    out_at = max(n for n, i in enumerate(second) if i.get("type") == "function_call_output")
    user_at = max(n for n, i in enumerate(second) if i.get("role") == "user")
    assert user_at > out_at
    third = json.dumps(srv.requests[2]["input"])
    assert "finished" in third and "Answer first." in third and "background job 1" in third
    kinds = [kind for kind, _ in events]
    assert "tool_background" in kinds and "background_result" in kinds
    journal = [json.loads(line) for line in (h / "log" / "journal.jsonl").read_text().splitlines()]
    done = [e for e in journal if e.get("kind") == "tool_result" and e.get("tool") == "bash"]
    assert len(done) == 1 and done[0]["exit_code"] == 0 and done[0]["background"] is True
    assert "finished" in json.dumps(transcript(h))
    from freehand import control
    shown = [e for e in control.history(h) if e.get("type") == "tool" and e.get("name") == "bash"]
    assert len(shown) == 1 and shown[0]["done"] and "finished" in shown[0]["output"]


def test_mid_tool_steering_also_works_on_chat_completions(tmp_path):
    srv = FakeChat([{"tool_calls": [("bash", {"command": "sleep 1.0; echo chat-finished"})]},
                    {"content": "Chat answer."}, {"content": "Chat done."}])
    try:
        h, agent = interactive_agent(tmp_path, srv.url, provider="openai-chat", model="fake-chat",
                                     api_key_env=None, api_base=srv.url)
        started = threading.Event()
        agent.observer = lambda kind, data: started.set() if kind == "tool_start" else None
        thread, result = submit_in_thread(agent, "run it")
        assert started.wait(5)
        agent.queue_message("quick question")
        thread.join(10)
        assert not thread.is_alive() and "error" not in result, result
        assert result["value"] == ("replied", "Chat done.")
    finally:
        srv.close()
    assert len(srv.requests) == 3
    second = json.dumps(srv.requests[1]["messages"])
    assert "quick question" in second and "still running" in second
    third = json.dumps(srv.requests[2]["messages"])
    assert "chat-finished" in third and "Chat answer." in third


def test_mid_tool_steering_off_keeps_waiting_for_the_command(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="sleep 0.8; echo slept")], [say("Checked both.")]])
    try:
        h, agent = interactive_agent(tmp_path, srv.url, mid_tool_steering=False)
        events: list[str] = []
        started = threading.Event()

        def observe(kind, data):
            events.append(kind)
            if kind == "tool_start":
                started.set()

        agent.observer = observe
        thread, result = submit_in_thread(agent, "check a")
        assert started.wait(5)
        agent.queue_message("also check b")
        thread.join(10)
        assert not thread.is_alive() and result["value"] == ("replied", "Checked both.")
    finally:
        srv.close()
    assert len(srv.requests) == 2 and "tool_background" not in events and "background_result" not in events
    second = srv.requests[1]["input"]
    text = json.dumps(second)
    assert "slept" in text and "also check b" in text
    out_at = max(n for n, i in enumerate(second) if i.get("type") == "function_call_output")
    user_at = max(n for n, i in enumerate(second) if i.get("role") == "user")
    assert user_at > out_at


def test_a_background_command_still_hits_its_timeout(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="sleep 30", timeout_s=1)],
                         [say("Answer first.")], [say("Timed out.")]])
    try:
        h, agent = interactive_agent(tmp_path, srv.url)
        started = threading.Event()
        agent.observer = lambda kind, data: started.set() if kind == "tool_start" else None
        thread, result = submit_in_thread(agent, "run it")
        assert started.wait(5)
        agent.queue_message("quick question")
        thread.join(10)
        assert not thread.is_alive() and result["value"] == ("replied", "Timed out.")
    finally:
        srv.close()
    assert "killed after 1s timeout" in json.dumps(transcript(h))
    journal = [json.loads(line) for line in (h / "log" / "journal.jsonl").read_text().splitlines()]
    done = [e for e in journal if e.get("kind") == "tool_result" and e.get("tool") == "bash"]
    assert done and done[0]["killed"] is True and done[0]["background"] is True


def test_stopping_the_turn_kills_a_background_command(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="echo $$ > pid; sleep 30")],
                         [say("Answer first.")], [say("never")]])
    try:
        h, agent = interactive_agent(tmp_path, srv.url)
        started = threading.Event()
        seen_calls = 0

        def observe(kind, data):
            nonlocal seen_calls
            if kind == "tool_start":
                started.set()
            elif kind == "model_call":
                seen_calls += 1

        agent.observer = observe
        thread, result = submit_in_thread(agent, "run it")
        assert started.wait(5)
        pid_file = tmp_path / "work" / "pid"
        wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(), what="pid file")
        pid = int(pid_file.read_text())
        agent.queue_message("quick question")
        wait_until(lambda: seen_calls >= 2, what="the answer to the queued message")
        time.sleep(0.2)
        agent.cancel()
        thread.join(10)
        assert not thread.is_alive() and isinstance(result.get("error"), Exception)
        wait_until(lambda: subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode != 0,
                   what="the background command to exit")
        assert agent._jobs == [] and agent._done_jobs == []
    finally:
        srv.close()


def test_several_messages_during_one_command_each_get_an_answer(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="sleep 1.2; echo done")],
                         [say("First answer.")], [say("Second answer.")], [say("All done.")]])
    try:
        h, agent = interactive_agent(tmp_path, srv.url)
        started = threading.Event()
        calls = 0

        def observe(kind, data):
            nonlocal calls
            if kind == "tool_start":
                started.set()
            elif kind == "model_call":
                calls += 1

        agent.observer = observe
        thread, result = submit_in_thread(agent, "run it")
        assert started.wait(5)
        agent.queue_message("one")
        wait_until(lambda: calls >= 2, what="the first answer")
        agent.queue_message("two")
        wait_until(lambda: calls >= 3, what="the second answer")
        thread.join(10)
        assert not thread.is_alive() and result["value"] == ("replied", "All done.")
    finally:
        srv.close()
    assert len(srv.requests) == 4
    assert "First answer." in json.dumps(srv.requests[3]["input"])
    assert "Second answer." in json.dumps(srv.requests[3]["input"])


def test_the_web_controller_reports_a_backgrounded_command_and_its_result(client):
    srv = FakeResponses([[call("bash", 1, command="echo begun; sleep 1.2; echo web-done")], [say("Web answer.")],
                         [say("Web done.")]])
    try:
        from freehand import session
        session.save_setting("api_base", srv.url)
        session.set_trust(client.hub.cwd, True)
        sid, seen = client.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "run it"})[0] == 200
        wait_for(lambda: any(e["type"] == "tool_output" for e in seen), what="the command to start")
        assert client.request(at + "/message", {"text": "quick question"}) == (200, {"result": "queued"})
        wait_for(lambda: any(e["type"] == "idle" for e in seen), timeout=10, what="the turn to end")
    finally:
        srv.close()
    assert len(srv.requests) == 3
    started = next(e for e in seen if e["type"] == "tool_end" and "background" in str(e.get("status")))
    assert started["ok"] is True and "background job 1" in started["output"]
    done = [e for e in seen if e["type"] == "tool" and e.get("name") == "bash"]
    assert done and "web-done" in done[-1]["output"]
    users = [e for e in seen if e["type"] == "user"]
    assert users[-1]["text"] == "quick question" and users[-1].get("queued")
    assert any(e["type"] == "turn_end" and e.get("status") == "replied" for e in seen)


def test_a_goal_waits_for_the_background_command_instead_of_spinning(tmp_path):
    main = FakeResponses([[call("bash", 1, command="echo begun; sleep 1.0; echo finished")],
                          [say("Answer while running.")], [say("Work one.")], [say("Work two.")],
                          [say("Work three.")]])
    reviewer = FakeChat([{"content": "goal achieved."}])
    web = api.Client(tmp_path / "project")
    try:
        from freehand import session
        session.set_trust(web.hub.cwd, True)
        session.save_setting("api_base", main.url)
        session.save_setting("goal_reviewer", {"provider": "openai-chat", "api_base": reviewer.url,
                                               "model": "deepseek-v4-pro", "auth": "none"})
        sid, seen = web.request("/api/sessions", {})[1]["id"], []
        at = f"/api/sessions/{sid}"
        web.events(sid, seen)
        status, result = web.request(at + "/goal", {"text": "finish the task"})
        assert status == 200 and result["result"] == "started"
        wait_for(lambda: any(e["type"] == "tool_output" for e in seen), what="the command to start")
        assert web.request(at + "/message", {"text": "what is the plan?"}) == (200, {"result": "queued"})
        wait_for(lambda: web.request(at)[1]["state"]["goal"]["achieved"] is True, timeout=10,
                 what="the goal to be achieved")
    finally:
        main.close()
        reviewer.close()
        web.close()
    assert len(main.requests) == 5 and len(reviewer.requests) == 1
    assert "what is the plan?" in json.dumps(main.requests[1]["input"])
    assert "finished" in json.dumps(main.requests[2]["input"])
