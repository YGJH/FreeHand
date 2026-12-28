"""Load markdown prompt templates for the goal module."""
from __future__ import annotations

import re
from pathlib import Path

PROMPTS_DIR = Path(__file__).with_name("goal_prompts")
_SECTION = re.compile(r"\{\{#if (\w+)\}\}(.*?)\{\{/if\}\}", re.S)
_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


def read_prompt(name: str) -> str:
    path = PROMPTS_DIR / (name if name.endswith(".md") else name + ".md")
    text = path.read_text(encoding="utf-8")
    text = text.replace("\\\n", "")
    return text.strip("\n")


def render_prompt(name: str, **values: object) -> str:
    text = read_prompt(name)
    def section(match: re.Match[str]) -> str:
        key, body = match.group(1), match.group(2)
        return body if values.get(key) else ""
    while True:
        updated = _SECTION.sub(section, text)
        if updated == text:
            break
        text = updated
    text = _PLACEHOLDER.sub(lambda m: "" if values.get(m.group(1)) is None else str(values[m.group(1)]), text)
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n")
