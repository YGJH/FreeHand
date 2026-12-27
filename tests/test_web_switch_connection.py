"""In an open conversation the picker's other connection groups ask before switching and dropping context."""
from __future__ import annotations

import json

from freehand import ui
import test_connections as connections
import test_web_e2e as e2e
import test_workbench as wb
from test_web_workbench import start

client = wb.client
chrome_page = e2e.chrome_page
A_BASE, B_BASE = "https://a.example/v1", "https://b.example/v1"
CLAUDE, DEEPSEEK = "anthropic/claude-opus-5.5", "deepseek-v4-pro"


def services(client, monkeypatch):
    a = connections.add(client, "A", {"provider": "anthropic", "api_base": A_BASE, "model": CLAUDE},
                        key="fake-a", default=True)
    b = connections.add(client, "B", {"provider": "openai-chat", "api_base": B_BASE, "model": DEEPSEEK},
                        key="fake-b")
    monkeypatch.setattr(ui, "models_now", lambda cfg: [CLAUDE, "shared"]
                        if cfg["api_base"] == A_BASE else [DEEPSEEK, "shared"])
    return a, b


def open_groups(page):
    page.eval("closeMenus(); pickModelAndEffort()")
    page.wait_for("!view.modelsLoading && Boolean(document.querySelector('.picker-switch:not([hidden])'))")


def choose_other(page, connection, model):
    page.eval("document.querySelector('.picker-switch').click()")
    page.eval(f"[...document.querySelectorAll('.picker-item')]"
              f".find((b) => b.dataset.connection === {json.dumps(connection)}).click()")
    option = (f"[...document.querySelectorAll('.model-list button')].find((b) => "
              f"b.dataset.connection === {json.dumps(connection)} && b.title === {json.dumps(model)})")
    page.wait_for(f"Boolean({option})")
    page.eval(f"{option}.click()")
    page.wait_for("Boolean(document.querySelector('dialog.switch-dialog[open]'))")


def test_switching_connection_warns_and_starts_fresh_by_default(client, chrome_page, monkeypatch):
    page = chrome_page
    a, b = services(client, monkeypatch)
    sid = wb.create(client)
    c = client.hub.controller(sid)
    c.agent.items = [c.agent.provider.user([{"type": "input_text", "text": "old question"}])]
    c.agent.meta["last_context_tokens"] = 1234
    c.agent.save_transcript()
    c.agent.save_meta()
    start(page, client, sid)
    open_groups(page)
    choose_other(page, b, DEEPSEEK)
    text = page.eval("document.querySelector('dialog.switch-dialog').textContent")
    assert "Switch to B?" in text and "Billing after this switch" in text
    assert "Earlier context" in text and "1,234 tokens" in text and "Files and conversation" in text
    assert "per 1M input tokens" in text and "Keeping it" in text
    assert "Start fresh (default)" in text and "Keep conversation" in text
    assert "API format changes" in text and "reasoning cannot be carried over" in text
    assert page.eval("document.querySelector('dialog.switch-dialog input[value=fresh]').checked") is True
    page.eval("document.querySelector('dialog.switch-dialog .btn.ink').click()")
    page.wait_for(f"view.state && view.state.connection === {json.dumps(b)} && "
                  "!document.querySelector('dialog.switch-dialog[open]')")
    assert page.eval("view.state.model") == DEEPSEEK and page.eval("view.state.items") == 0
    cfg = json.loads((c.dir / "config.json").read_text())
    assert cfg["connection_id"] == b and cfg["api_base"] == B_BASE and cfg["provider"] == "openai-chat"
    assert json.loads((c.dir / "transcript.json").read_text()) == {"items": []}
    assert page.eval("document.getElementById('toasts').textContent").lower().find("started fresh") >= 0
    assert not page.exceptions and not page.console_errors


def test_keeping_the_conversation_uses_the_selected_option(client, chrome_page, monkeypatch):
    page = chrome_page
    a, b = services(client, monkeypatch)
    sid = wb.create(client)
    c = client.hub.controller(sid)
    c.agent.items = [c.agent.provider.user([{"type": "input_text", "text": "old question"}])]
    c.agent.save_transcript()
    c.agent.save_meta()
    start(page, client, sid)
    open_groups(page)
    choose_other(page, b, DEEPSEEK)
    page.eval("document.querySelector('dialog.switch-dialog input[value=keep]').click()")
    assert page.eval("document.querySelector('dialog.switch-dialog input[value=keep]').checked") is True
    page.eval("document.querySelector('dialog.switch-dialog .btn.ink').click()")
    page.wait_for(f"view.state && view.state.connection === {json.dumps(b)} && "
                  "!document.querySelector('dialog.switch-dialog[open]')")
    assert page.eval("view.state.items") == 1
    assert len(c.agent.items) == 1 and c.agent.items[0]["role"] == "user"
    assert "converted to the Chat Completions API format" in " ".join(c.agent.notes)
    assert not page.exceptions and not page.console_errors
