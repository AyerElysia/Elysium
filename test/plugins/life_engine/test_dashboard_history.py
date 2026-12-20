"""Operator-only message history and explicit platform sync contracts."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.monitor.history import (
    DashboardHistory,
    HistoryError,
    _MessageRow,
)
from plugins.life_engine.tools.platform_history_sync import (
    LifeEngineSyncPlatformHistoryTool,
)


def _plugin() -> Any:
    history = SimpleNamespace(
        enabled=True,
        tool_max_limit=100,
        max_scan_rows_per_stream=240,
        core_max_result_bytes=8192,
    )
    return SimpleNamespace(config=SimpleNamespace(history_retrieval=history))


def _row(position: int, text: str, *, stream_id: str = "s1") -> _MessageRow:
    return _MessageRow(
        position=position,
        message_id=f"m{position}",
        stream_id=stream_id,
        person_id="qq:u1",
        occurred_at=1_700_000_000.0 + position,
        message_type="text",
        text=text,
        reply_to="",
        platform="qq",
    )


@pytest.fixture
def dashboard(monkeypatch):
    search = DashboardHistory(_plugin().config.history_retrieval)
    monkeypatch.setattr(search, "_resolve_streams", AsyncMock(return_value=("s1",)))
    monkeypatch.setattr(search, "_frontier", AsyncMock(return_value=300))
    return search


async def test_budgeted_pages_keep_each_position_once(dashboard, monkeypatch):
    rows = [_row(i, "细节🌸" * 600) for i in range(300, 269, -1)]

    async def load(**kw):
        return [r for r in rows if r.position < (kw["before"] or 301)][: kw["limit"]]

    monkeypatch.setattr(dashboard, "_load_rows", load)
    cursor = ""
    positions = []
    for _ in range(32):
        page = await dashboard.search(stream_id="s1", limit=30, cursor=cursor)
        assert (
            page["delivered_bytes"]
            == len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode())
            <= 8192
        )
        for item in page["items"]:
            assert not item["exact"]
            assert rows[0].text.startswith(item["text"])
            positions.append(item["position"])
        if not page["has_more"]:
            break
        cursor = page["continuation"]
        assert cursor
    assert positions == [r.position for r in rows]
    dashboard._frontier.assert_awaited_once()


async def test_local_search_and_cursor_binding(dashboard, monkeypatch):
    rows = [
        _row(10, "before"),
        _row(9, "Needle A"),
        _row(8, "between"),
        _row(7, "needle B"),
        _row(6, "after"),
    ]

    async def load(**kw):
        return [r for r in rows if r.position < (kw["before"] or 301)]

    monkeypatch.setattr(dashboard, "_load_rows", load)
    merged = await dashboard.search(query="needle")
    assert [item["position"] for item in merged["items"]] == [10, 9, 8, 7, 6]
    first = await dashboard.search(query="needle", limit=1)
    cursor = first["continuation"]
    second = await dashboard.search(query="needle", limit=1, cursor=cursor)
    assert [item["position"] for item in second["items"]] == [7, 6]
    with pytest.raises(HistoryError, match="changed"):
        await dashboard.search(query="other", cursor=cursor)
    with pytest.raises(HistoryError, match="invalid"):
        await dashboard.search(query="needle", cursor="bad")


async def test_scope_is_rechecked_and_never_broadens(monkeypatch):
    from plugins.life_engine.service import LifeEngineService

    search = DashboardHistory(_plugin().config.history_retrieval)
    with pytest.raises(HistoryError, match="select"):
        await search.search(query="test", cross_stream=False)

    owner = SimpleNamespace(instance_id="chat_global")
    service = SimpleNamespace(
        consciousness_registry=SimpleNamespace(get_for_stream=lambda sid: owner)
    )
    monkeypatch.setattr(LifeEngineService, "get_instance", lambda: service)

    @asynccontextmanager
    async def session():
        data = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: ["s1"]))
        yield SimpleNamespace(execute=AsyncMock(return_value=data))

    monkeypatch.setattr("plugins.life_engine.monitor.history.get_db_session", session)
    assert await search._resolve_streams("", operation="search") == ("s1",)
    with pytest.raises(HistoryError, match="unknown"):
        await search.search(stream_id="not-found")
    owner.instance_id = "private_voice"
    with pytest.raises(HistoryError, match="no available"):
        await search.search(stream_id="s1")
    search.config.enabled = False
    with pytest.raises(HistoryError, match="disabled"):
        await search.search(query="abc")


async def test_platform_sync_is_explicit_content_free_and_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing: set[str] = set()
    stream = SimpleNamespace(
        stream_id="s1",
        person_id="qq:u1",
        platform="qq",
        chat_type="private",
        group_id=None,
    )

    class _ScalarResult:
        def __init__(self, value: Any) -> None:
            self.value = value

        def scalar_one_or_none(self) -> Any:
            return self.value

        def scalars(self) -> _ScalarResult:
            return self

        def all(self) -> list[str]:
            return list(self.value)

    class _Session:
        async def execute(self, statement: Any) -> _ScalarResult:
            sql = str(statement)
            if "FROM chat_streams" in sql:
                return _ScalarResult(stream)
            if "FROM person_info" in sql:
                return _ScalarResult("u1")
            if "FROM messages" in sql:
                return _ScalarResult(existing)
            raise AssertionError(sql)

        def add_all(self, rows: list[Any]) -> None:
            existing.update(row.message_id for row in rows)

    @asynccontextmanager
    async def _session() -> Any:
        yield _Session()

    async def _adapter(**_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "data": {
                "messages": [
                    {
                        "message_id": "platform-m1",
                        "time": 1_700_000_000,
                        "sender": {"user_id": "u1"},
                        "message": [{"type": "text", "data": {"text": "private body"}}],
                    }
                ]
            },
        }

    monkeypatch.setattr(
        "plugins.life_engine.tools.platform_history_sync.get_db_session", _session
    )
    monkeypatch.setattr(
        "plugins.life_engine.tools.platform_history_sync.send_adapter_command", _adapter
    )
    tool = LifeEngineSyncPlatformHistoryTool(plugin=_plugin())  # type: ignore[arg-type]

    ok1, first = await tool.execute(stream_id="s1")
    ok2, second = await tool.execute(stream_id="s1")

    assert ok1 is ok2 is True
    assert isinstance(first, dict) and isinstance(second, dict)
    assert first["inserted_count"] == 1
    assert second["inserted_count"] == 0
    assert first["experience_semantics"] == "platform_cache_not_live_experience"
    assert "private body" not in json.dumps(first)


async def test_dashboard_cursor_stays_small_with_many_surfaces(dashboard, monkeypatch):
    streams = tuple(str(i).zfill(64) for i in range(200))
    monkeypatch.setattr(dashboard, "_resolve_streams", AsyncMock(return_value=streams))
    monkeypatch.setattr(
        dashboard,
        "_load_rows",
        AsyncMock(
            return_value=[
                _row(i, "needle", stream_id=streams[0]) for i in range(81, 0, -1)
            ]
        ),
    )
    page = await dashboard.search(query="needle", limit=3)
    assert page["delivered_bytes"] <= 8192
    assert len(page["continuation"]) < 512
    assert page["items"][0]["text"] == "needle"
    monkeypatch.setattr(
        dashboard, "_resolve_streams", AsyncMock(return_value=streams[:-1])
    )
    with pytest.raises(HistoryError, match="changed"):
        await dashboard.search(query="needle", cursor=page["continuation"])


async def test_history_http_failure_never_looks_like_an_empty_success(monkeypatch):
    from fastapi import FastAPI
    from plugins.life_engine.monitor.router import MessageTimelineRouter

    app = FastAPI()
    MessageTimelineRouter.register_endpoints(SimpleNamespace(app=app, plugin=_plugin()))
    endpoint = next(r.endpoint for r in app.routes if r.path == "/api/history_search")
    failure = AsyncMock(side_effect=RuntimeError("private detail"))
    monkeypatch.setattr(DashboardHistory, "_resolve_streams", failure)
    reply = await endpoint(query="abc")
    assert reply.status_code == 503
    assert b"private detail" not in reply.body
    assert json.loads(reply.body)["error"]["code"] == "evidence_store_unavailable"
