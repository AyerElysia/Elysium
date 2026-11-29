"""Verify the archived narrative storage format and reading behavior."""

from __future__ import annotations

import json
from pathlib import Path

from plugins.life_engine.narrative.store import NarrativeStore
from plugins.life_engine.trace.store import LifeTraceStore


def _fill_river(tmp_path: Path, count: int = 3) -> LifeTraceStore:
    trace = LifeTraceStore(tmp_path)
    for index in range(count):
        trace.record_moment(
            kind="intent", summary=f"形成意向 {index}", operation="formed"
        )
    return trace


# ── 1. NarrativeStore ───────────────────────────────────────


def test_pending_respects_cursor_and_excludes_narrative(tmp_path: Path) -> None:
    trace = _fill_river(tmp_path, count=2)
    store = NarrativeStore(tmp_path)

    pending = store.pending_moments(trace.recent(limit=50))
    assert len(pending) == 2

    store.consolidate(text="这两天我形成了两个念头。", quiet=False, moment_count=2)

    trace.record_moment(kind="narrative", summary="写下自我叙事", operation="written")
    trace.record_moment(kind="thought_stream", summary="闭合一条思考", operation="completed")

    pending_after = store.pending_moments(trace.recent(limit=50))
    # narrative 自身不算素材；游标之前的旧记录也不再出现
    assert len(pending_after) == 1
    assert pending_after[0].kind == "thought_stream"


def test_consolidate_appends_entry_and_autobiography(tmp_path: Path) -> None:
    store = NarrativeStore(tmp_path)
    entry = store.consolidate(text="我开始有了来路。", quiet=False, moment_count=3)

    assert entry.moment_count == 3
    assert not entry.quiet
    last = store.last_entry()
    assert last is not None and last.entry_id == entry.entry_id

    autobiography = store.autobiography_path.read_text(encoding="utf-8")
    assert "我开始有了来路。" in autobiography

    state = store.load_state()
    assert state["cursor_timestamp"] == entry.timestamp
    assert state["last_consolidated_at"] == entry.timestamp


def test_quiet_consolidation_advances_cursor_without_autobiography(tmp_path: Path) -> None:
    store = NarrativeStore(tmp_path)
    entry = store.consolidate(text="", quiet=True, moment_count=4)

    assert entry.quiet
    assert not store.autobiography_path.exists()
    assert store.load_state()["cursor_timestamp"] == entry.timestamp
    # quiet 回望也保留在 entries 里——它是有效沉淀，不是缺席
    assert store.last_entry() is not None


def test_entries_jsonl_is_append_only_format(tmp_path: Path) -> None:
    store = NarrativeStore(tmp_path)
    store.consolidate(text="第一段。", quiet=False, moment_count=1)
    store.consolidate(text="", quiet=True, moment_count=0)

    lines = store.entries_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    first, second = (json.loads(line) for line in lines)
    assert first["text"] == "第一段。"
    assert second["quiet"] is True
    # 第二段的 period_start 衔接第一段的 period_end——同一条时间线
    assert second["period_start"] == first["period_end"]
