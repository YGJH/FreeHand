"""Moving an open session to another saved connection keeps the billing and context choice explicit."""
from __future__ import annotations

import json

from freehand import session
import test_connections as connections
import test_workbench as wb

client = wb.client


def post(client, sid, action, **data):
    return client.request(f"/api/sessions/{sid}/{action}", data)


def setup(client):
    a = connections.add(client, "Chat A", {"provider": "openai-chat", "api_base": "https://a.example/v1",
                                           "model": "deepseek-v4-pro", "auth": "none"}, default=True)
    b = connections.add(client, "GPT B", {"provider": "openai-responses", "api_base": "https://api.openai.com/v1",
                                          "model": "gpt-6-luna"}, key="fake-gpt-key")
    sid = wb.create(client)
    c = client.hub.controller(sid)
    c.agent.items = [{"role": "user", "content": "old conversation context"}]
    c.agent.meta["last_context_tokens"] = 1234
    c.agent.save_transcript()
    c.agent.save_meta()
    return sid, a, b, c


def test_preview_reports_billing_context_and_cost(client):
    sid, a, b, c = setup(client)
    status, preview = post(client, sid, "connection-preview", id=b, model="gpt-6-luna")
    assert status == 200, preview
    assert preview["connection"] == {"id": b, "name": "GPT B"}
    assert preview["provider"] == "openai-responses" and preview["format_changes"] is True
    assert preview["billing"]["mode"] == "pay_per_token"
    assert "ChatGPT" not in preview["billing"]["title"] or "API" in preview["billing"]["title"]
    assert preview["context"] == {"items": 1, "tokens": 1234, "estimated": False, "window": preview["context"]["window"]}
    assert preview["pricing"]["input_per_million"] == 0.1
    assert preview["pricing"]["estimated_history_input_usd"] > 0
    assert preview["files_preserved"] is True


def test_switch_fresh_is_default_and_drops_old_context_without_changing_defaults(client):
    sid, a, b, c = setup(client)
    before_defaults = session.read_settings()
    status, result = post(client, sid, "connection", id=b, model="gpt-6-luna", keep_context=False)
    assert status == 200, result
    state = result["state"]
    assert result["queued"] is False
    assert state["model"] == "gpt-6-luna" and state["provider"] == "openai-responses"
    assert state["connection"] == b and state["items"] == 0 and state["context_tokens"] == 0
    assert c.agent.items == []
    assert json.loads((c.dir / "transcript.json").read_text()) == {"items": []}
    cfg = json.loads((c.dir / "config.json").read_text())
    assert cfg["connection_id"] == b and cfg["api_base"] == "https://api.openai.com/v1"
    assert cfg["provider"] == "openai-responses" and cfg["model"] == "gpt-6-luna"
    assert cfg.get("gateway") in (None, {}) and cfg.get("model_options") in (None, {})
    assert any(e.get("kind") == "api_switch" and e.get("cleared") is True for e in
               map(json.loads, (c.dir / "log" / "journal.jsonl").read_text().splitlines()))
    assert session.read_settings()["active_connection"] == a
    assert session.read_settings()["model"] == before_defaults.get("model")


def test_switch_keep_converts_the_transcript_and_reports_reasoning_loss(client):
    sid, a, b, c = setup(client)
    status, result = post(client, sid, "connection", id=b, model="gpt-6-luna", keep_context=True)
    assert status == 200, result
    state = result["state"]
    assert state["items"] == 1 and state["connection"] == b
    items = json.loads((c.dir / "transcript.json").read_text())["items"]
    assert items[0]["type"] == "message" and items[0]["role"] == "user"
    assert any("converted to the OpenAI Responses API format" in n for n in c.agent.notes)
    assert "earlier reasoning" in " ".join(c.agent.notes)


def test_switch_queues_while_a_turn_is_running(client):
    sid, a, b, c = setup(client)
    with c.lock:
        c.busy = True
    status, result = post(client, sid, "connection", id=b, model="gpt-6-luna", keep_context=True)
    assert status == 200, result
    assert result["queued"] is True and result["state"]["pending"]["connection"]["id"] == b
    assert c.agent.cfg["connection_id"] == a
    with c.lock:
        c.busy = False
    assert c.apply_pending() is None
    assert c.agent.cfg["connection_id"] == b and c.agent.items


def test_switch_rejects_missing_connection_and_keeps_state(client):
    sid, a, b, c = setup(client)
    status, result = post(client, sid, "connection", id="missing", model="gpt-6-luna", keep_context=False)
    assert status == 409, result
    assert c.agent.cfg["connection_id"] == a and len(c.agent.items) == 1
