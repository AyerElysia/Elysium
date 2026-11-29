"""Diary census and cooldown storage for the file-care opportunity."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_DIARY_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})")


_FILE_CARE_STATE = "runtime/file_care_state.json"
_FILE_CARE_COOLDOWN_HOURS = 168.0
_FILE_CARE_MIN_TOP_LEVEL = 60
_FILE_CARE_MIN_DAY_FRAGMENTS = 6


def inspect_handwritten_diary_clutter(
    diaries_root: Path,
    *,
    min_top_level: int = _FILE_CARE_MIN_TOP_LEVEL,
    min_day_fragments: int = _FILE_CARE_MIN_DAY_FRAGMENTS,
) -> dict[str, Any] | None:
    """Return a census when top-level handwritten diaries look crowded.

    Does not recommend a filing scheme. Witness projections are ignored.
    """
    if not diaries_root.is_dir():
        return None
    dated: dict[str, list[str]] = {}
    for entry in diaries_root.iterdir():
        if not entry.is_file() or entry.suffix.lower() != ".md":
            continue
        match = _DIARY_DATE_PREFIX.match(entry.name)
        if match is None:
            continue
        dated.setdefault(match.group(1), []).append(entry.name)
    if not dated:
        return None
    total = sum(len(names) for names in dated.values())
    busiest_day, busiest_names = max(
        dated.items(), key=lambda item: (len(item[1]), item[0])
    )
    if total < min_top_level and len(busiest_names) < min_day_fragments:
        return None
    return {
        "total": total,
        "days": len(dated),
        "earliest": min(dated),
        "latest": max(dated),
        "busiest_day": busiest_day,
        "busiest_count": len(busiest_names),
    }


def _file_care_state_path(workspace: Path) -> Path:
    return workspace / _FILE_CARE_STATE


def _read_file_care_invited_at(workspace: Path) -> datetime | None:
    path = _file_care_state_path(workspace)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        raw = str(payload.get("last_invited_at") or "").strip()
        if not raw:
            return None
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _write_file_care_invited_at(workspace: Path, when: datetime) -> None:
    path = _file_care_state_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"last_invited_at": when.isoformat()},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
