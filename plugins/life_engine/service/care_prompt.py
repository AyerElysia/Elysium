"""Render the editable guidance carried by a care emergence."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

PROMPT_FILENAME = "CARE_EMERGENCE.md"
_DEFAULT_PROMPT_PATH = Path(__file__).resolve().parents[1] / "templates" / PROMPT_FILENAME
_PROMPT_TOKEN = re.compile(r"\{(occurrence_id|receiver)\}")


async def render_care_emergence_prompt(
    workspace: Path, *, occurrence_id: str, receiver: str,
) -> str:
    """Read the current workspace guidance and expand its two literal tokens."""
    prompt_path = workspace / PROMPT_FILENAME
    try:
        prompt = await asyncio.to_thread(prompt_path.read_text, encoding="utf-8")
    except FileNotFoundError:
        prompt = await asyncio.to_thread(_DEFAULT_PROMPT_PATH.read_text, encoding="utf-8")

    tokens = {"occurrence_id": occurrence_id, "receiver": receiver}
    return _PROMPT_TOKEN.sub(lambda match: tokens[match.group(1)], prompt.strip())
