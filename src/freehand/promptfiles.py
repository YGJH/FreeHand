"""Load markdown prompt templates for the goal module."""
from __future__ import annotations

import re
from pathlib import Path

PROMPTS_DIR = Path(__file__).with_name("goal_prompts")
_SECTION = re.compile(r"\{\{#if (\w+)\}\}(.*?)\{\{/if\}\}", re.S)
_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
# Read once with the code that imports this module: a long-running process must not mix old code with new templates.
_SNAPSHOT = {path.stem: path.read_text(encoding="utf-8") for path in PROMPTS_DIR.glob("*.md")}


def read_prompt(name: str) -> str:
    key = name[:-3] if name.endswith(".md") else name
    try:
        text = _SNAPSHOT[key]
    except KeyError:
        path = PROMPTS_DIR / f"{key}.md"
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

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values or values[key] is None:
            raise ValueError(f"prompt template {name} requires {key}")
        return str(values[key])

    text = _PLACEHOLDER.sub(replace, text)
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n")
