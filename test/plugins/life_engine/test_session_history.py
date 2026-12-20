"""Regression tests for Session history reads. No model or network calls."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.service.event_bus import LifeEvent
from plugins.life_engine.service.history_view import (
    HistoryAccess,
    HistoryError,
    pack,
    ref,
)
from plugins.life_engine.service.session_history import SessionHistory, validate
from plugins.life_engine.service.tool_manifests import (
    get_tool_manifest,
    heartbeat_tool_classes,
)
from plugins.life_engine.tools import history as tool


def event(i, body="聊天🌙", sid="A", kind="chat.message.received"):
    return LifeEvent(
        event_id=f"m{i}",
        sequence=i,
        timestamp=f"2026-12-18T23:40:{i % 60:02d}+08:00",
        source="adapter",
        channel="chat",
        event_type=kind,
        content=body,
        stream_id=sid,
        source_instance_id="chat_global",
        occurrence_id=f"o{i}",
        metadata={
            "chat": {
                "stream_id": sid,
                "message_id": f"m{i}",
                "sender": {"name": "user"},
            }
        },
    )


class Ledger:
    """In-memory store with no writes or consumer interfaces."""

    def __init__(self, rows):
        self.rows = rows

    async def read_tail(self, n):
        return self.rows[-n:]

    async def get_by_occurrence_id(self, oid):
        return next((e for e in self.rows if e.occurrence_id == oid), None)

    async def scan_window(
        self, *, after_position=0, before_position=None, limit, descending=False, **_kw
    ):
        page = [
            x
            for x in self.rows
            if x.sequence > after_position
            and (before_position is None or x.sequence < before_position)
        ]
        return (page[::-1] if descending else page)[:limit]


def route(sid, kind="private", who="person:same"):
    return N(
        stream_id=sid,
        surface_ref="surface:" + sid,
        chat_type=kind,
        audience_ref=who,
        platform="test",
        display_name="duplicate",
    )


def history(rows, internal=False):
    access = HistoryAccess(
        "chatter", "A", "" if internal else "A", {"A": route("A")}, internal
    )
    return SessionHistory(Ledger(rows), access, LifeEngineConfig().session_history)


async def test_no_query_defaults_to_latest_in_order_and_pages_stay_stable():
    h = history([event(i) for i in range(1, 35)])
    page = await h.read()
    assert [m["ref"] for m in page["items"]] == [ref(event(i)) for i in range(23, 35)]
    assert page["view"] == "chat"
    h.store.rows.append(event(35))
    older = await h.read(cursor=page["earlier"])
    assert older["items"][-1]["ref"] == ref(event(22))
    assert (await h.read(cursor=older["later"]))["items"] == page["items"]
    changed = history(h.store.rows, True)
    with pytest.raises(HistoryError, match="cursor"):
        await changed.read(cursor=page["earlier"])
    with pytest.raises(HistoryError, match="cursor"):
        await h.read(cursor="invented")


async def test_search_then_around_and_time_exclusive_end():
    rows = [event(1), event(2, "关键"), event(3), event(4, "关键")]
    h = history(rows)
    found = await h.read(
        query="关键", start="2026-12-18T15:40:02Z", end="2026-12-18T15:40:04Z"
    )
    assert [m["text"] for m in found["items"]] == ["关键"]
    around = await h.read(around=found["items"][0]["ref"], limit=3, view="activity")
    assert len(around["items"]) == 3
    assert around["items"][1]["turn_link"] == "unknown"
    assert around["center"] == ref(rows[1])
    assert (await h.read(open="life-event-occurrence:o2"))["text"] == "关键"


async def test_delivery_attempts_and_confirmations_are_distinct():
    rows = [
        event(i, kind="chat.message." + stage)
        for i, stage in enumerate(
            [
                "send_requested",
                "delivery_failed",
                "delivery_unknown",
                "delivery_confirmed",
                "delivery_confirmed",
            ],
            1,
        )
    ]
    h = history(rows)
    assert len((await h.read())["items"]) == 2
    assert [m["delivery"] for m in (await h.read(view="activity"))["items"]] == [
        "requested",
        "failed",
        "unknown",
        "confirmed",
        "confirmed",
    ]
    assert (await history(rows, True).read())["view"] == "activity"


async def test_utf8_pages_and_long_open_prove_complete_text():
    rows = [event(i, '🌸\n"\\' * 900) for i in range(1, 19)]
    h = history(rows)
    page = await h.read(around=ref(rows[7]))
    assert len(pack(page).encode()) <= 8192
    assert ref(rows[7]) in [i["ref"] for i in page["items"]]
    h.cfg.max_bytes = 2048
    page = await h.read(open=ref(rows[7]))
    whole = ""
    while True:
        assert len(pack(page).encode()) <= 2048
        assert page["offset"] == len(whole)
        whole += page["text"]
        if not page["next_chunk"]:
            break
        page = await h.read(cursor=page["next_chunk"])
    assert whole == rows[7].content


async def test_explicit_refs_cannot_escape_scope_or_rebuild_privileged_history():
    a = event(1)
    b = event(2, "other chat", "B")
    m = replace(
        event(3, kind="conscious_activity_model_turn"),
        source="life_chatter",
        content='{"provider_reasoning_content":"private reasoning"}',
    )
    h = history([a, b, m])
    assert len((await h.read())["items"]) == 1
    for kwargs in (
        dict(open=ref(b)),
        dict(around=b.occurrence_id),
        dict(scope="surface:B"),
        dict(open="ctxg_" + "a" * 64),
        dict(open="e:1:0000000000000000"),
    ):
        with pytest.raises(HistoryError):
            await h.read(**kwargs)
    assert "private reasoning" not in pack(await h.read(open=ref(m)))


async def test_shared_inbound_does_not_grant_another_sessions_model_turn():
    model = replace(
        event(2, kind="conscious_activity_model_turn"), source="life_chatter"
    )
    call = replace(
        event(3, kind="tool_result"),
        stream_id="",
        source="life_engine",
        channel="tool",
        source_instance_id="",
        metadata={"heartbeat_run_id": "id", "tool_name": "read"},
        content='{"result":{"password":"sensitive","text":"public"}}',
    )
    h = history([event(1), model, call], True)
    hb = SessionHistory(h.store, replace(h.access, session="heartbeat"), h.cfg)
    assert "sensitive" not in pack(await hb.read())
    assert "public" in pack(await hb.read(open=ref(call)))
    assert (await hb.read(open="o1"))["text"] == "聊天🌙"
    with pytest.raises(HistoryError):
        await hb.read(open=ref(model))
    with pytest.raises(HistoryError):
        await h.read(open=ref(call))


async def test_empty_scan_page_can_continue_across_sparse_activity():
    h = history([event(1, "needle"), *[event(i, "other") for i in range(2, 88)]])
    h.cfg.scan_rows = 64
    p = await h.read(query="needle")
    assert not p["items"] and p["earlier"]
    assert len((await h.read(cursor=p["earlier"]))["items"]) == 1


@pytest.mark.parametrize(
    "args",
    [
        {"scope": "self", "view": "chat"},
        {"scope": "global"},
        {"query": " "},
        {"end": "2026-12-19"},
        {"start": "2026-12-19T12:00:00Z", "end": "2026-12-19T11:59:59Z"},
        {"cursor": "a", "limit": 1},
        {"around": "a", "query": "b"},
        {"open": "a", "view": "activity"},
        {"limit": True},
        {"limit": 51},
        {"scope": "self", "cross_stream": True},
    ],
)
def test_reject_unsupported_combinations(args):
    with pytest.raises(HistoryError):
        validate(args, 50)


async def test_exact_tool_entry_permissions_and_config(monkeypatch):
    cfg = LifeEngineConfig()
    store = Ledger([event(1), event(2, sid="B"), event(3, sid="C")])
    actor = N(instance_id="chat_global", is_active=True)
    service = N(
        plugin=N(config=cfg),
        consciousness_registry=N(get_for_stream=lambda sid: actor),
        _get_life_event_store=lambda: store,
    )
    monkeypatch.setattr(tool, "_service_actor", lambda _: (service, "chat_global"))
    monkeypatch.setattr(tool, "get_life_engine_service", lambda: service)
    monkeypatch.setattr(
        tool,
        "load_reachable_surfaces",
        AsyncMock(return_value=[route("A"), route("B"), route("C", "group")]),
    )
    item = tool.SessionHistoryTool(service.plugin)
    item._bind_runtime_context(stream_id="A", message=N(stream_id="A", extra={}))
    assert (await item.execute())[0]
    assert (await item.execute(scope="surface:B"))[0]
    item._bind_runtime_context(stream_id="C", message=N(stream_id="C", extra={}))
    assert not (await item.execute(open="o1"))[0]
    item.trigger_message.extra["is_personal_opportunity_trigger"] = True
    assert json.loads((await item.execute())[1])["view"] == "activity"
    cfg.session_history.page_size = 5
    assert (
        item.to_schema()["function"]["parameters"]["properties"]["limit"]["default"]
        == 5
    )
    cfg.session_history.enabled = False
    assert not (await item.execute())[0]


def test_history_advertised_only_to_main_and_heartbeat():
    assert tool.SessionHistoryTool.to_schema()["function"]["name"] == "history"
    assert "history" in get_tool_manifest("chat")
    assert tool.SessionHistoryTool in heartbeat_tool_classes()
    assert all(
        "history" not in get_tool_manifest(k)
        for k in ("livestream", "voice_live", "memory_witness")
    )


def test_history_requires_enabled_plugin_config():
    from plugins.life_engine.core.plugin import LifeEnginePlugin

    cfg = LifeEngineConfig()
    assert tool.SessionHistoryTool not in LifeEnginePlugin().get_components()
    assert LifeEnginePlugin(cfg).get_components().count(tool.SessionHistoryTool) == 1
    cfg.session_history.enabled = False
    assert tool.SessionHistoryTool not in LifeEnginePlugin(cfg).get_components()


@pytest.mark.parametrize("enabled", [True, False])
async def test_history_instructions_and_heartbeat_tool_follow_config(tmp_path, enabled):
    from plugins.life_engine.core.chatter import LifeChatter
    from plugins.life_engine.service.core import LifeEngineService

    cfg = LifeEngineConfig()
    cfg.settings.workspace_path = str(tmp_path)
    cfg.session_history.enabled = enabled
    for name in (
        "SOUL",
        "HEARTBEAT",
        "SESSION_HISTORY_CHAT",
        "SESSION_HISTORY_HEARTBEAT",
    ):
        (tmp_path / f"{name}.md").write_text(f"guide-{name}", encoding="utf-8")

    service = N(
        plugin=N(config=cfg),
        _cfg=lambda: cfg,
        _selectable_storage_enabled=False,
        _subject_document_store=None,
        _plan_pool=None,
        session_mailbox=None,
        dsh_workers=None,
    )
    chat = LifeChatter.__new__(LifeChatter)
    chat.plugin = service.plugin
    chat._load_subject_authority_texts = AsyncMock(
        return_value={"SOUL.md": "guide-SOUL"}
    )
    main = await chat._build_chat_system_prompt(service)
    heartbeat = await LifeEngineService._build_heartbeat_system_prompt(service)
    assert main.count("guide-SESSION_HISTORY_CHAT") == int(enabled)
    assert heartbeat.count("guide-SESSION_HISTORY_HEARTBEAT") == int(enabled)
    assert "guide-SESSION_HISTORY_CHAT" not in heartbeat
    assert "guide-SESSION_HISTORY_HEARTBEAT" not in main
    assert LifeEngineService._get_nucleus_tools(service).count(
        tool.SessionHistoryTool
    ) == int(enabled)
