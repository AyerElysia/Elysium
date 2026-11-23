"""Shared semantic contract for the selectable authoritative event ledger."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from plugins.life_engine.service.event_bus import (
    LifeEvent,
    LifeEventChannel,
    RawEventGapError,
    RawEventStore,
)
from plugins.life_engine.storage.authority import (
    FileAuthorityRegistry,
    StaleAuthorityToken,
)
from plugins.life_engine.storage.contracts import (
    StorageBackendRuntime,
    StorageWriterRole,
)
from plugins.life_engine.storage.event_contracts import (
    LifeEventConsumerConflict,
    LifeEventOccurrenceConflict,
    LifeEventSnapshotImportPort,
    LifeEventSnapshotSourcePort,
    LifeEventStorePort,
)
from plugins.life_engine.storage.event_factory import open_life_event_store
from plugins.life_engine.storage.event_schema import ensure_life_event_schema
from plugins.life_engine.storage.factory import (
    LocalBackendSettings,
    StorageFactorySettings,
    open_storage_backend,
)
from plugins.life_engine.storage.migration.copy_authority import (
    CopyAuthorityToken,
    MySQLCopyAuthorityRegistry,
)
from plugins.life_engine.storage.migration.event_copy import (
    copy_life_events_from_sqlite,
)
from plugins.life_engine.storage.migration.event_export import (
    export_life_events_to_sqlite,
)
from plugins.life_engine.storage.models import (
    BackendGeneration,
    BackendKind,
    GenerationStatus,
)
from scripts.migrate_life_events import _snapshot_event_source


def _generation() -> BackendGeneration:
    return BackendGeneration(
        generation_id="life-event-local-v1",
        backend=BackendKind.LOCAL,
        schema_version=1,
        source_snapshot_sha256="1" * 64,
        root_hashes={"life-event": "2" * 64},
        frontiers={"life-event": 0},
        created_at="2026-08-04T00:00:00+00:00",
        verified_at="2026-08-04T00:01:00+00:00",
        status=GenerationStatus.VERIFIED,
    )


def test_life_event_migration_resolves_only_manifest_declared_source(
    tmp_path: Path,
) -> None:
    source = tmp_path / "sqlite" / "life_engine_workspace" / "life_events.sqlite3"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"exact-ledger-bytes")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest = {
        "sqlite": [
            {
                "source_relative": "life_engine_workspace/life_events.sqlite3",
                "backup_relative": "sqlite/life_engine_workspace/life_events.sqlite3",
                "backup_sha256": digest,
            }
        ]
    }

    assert _snapshot_event_source(tmp_path.resolve(), manifest) == source.resolve()
    manifest["sqlite"][0]["backup_sha256"] = "0" * 64
    with pytest.raises(RuntimeError, match="hash mismatch"):
        _snapshot_event_source(tmp_path.resolve(), manifest)


async def test_active_life_event_writer_cannot_relax_database_immutability(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, _, _, _):
        with pytest.raises(RuntimeError, match="only for candidate copy"):
            await ensure_life_event_schema(
                runtime,
                require_database_immutability=False,
            )


@asynccontextmanager
async def _local_store(
    tmp_path: Path,
) -> AsyncIterator[
    tuple[StorageBackendRuntime, LifeEventStorePort, FileAuthorityRegistry, object]
]:
    authority_path = tmp_path / "authority.json"
    registry = FileAuthorityRegistry(authority_path)
    await registry.register_generation(_generation())
    token = await registry.activate_generation(
        _generation().generation_id,
        expected_epoch=0,
        owner_id="life-event-contract",
        lease_seconds=300,
        confirm_previous_writers_stopped=True,
    )
    runtime = await open_storage_backend(
        StorageFactorySettings(
            enabled=True,
            authoritative_backend=BackendKind.LOCAL,
            backend_generation=_generation().generation_id,
            schema_version=1,
            authority_epoch=token.authority_epoch,
            authority_owner_id=token.owner_id,
            fencing_token_env="TEST_LIFE_EVENT_FENCE",
            local=LocalBackendSettings(
                database_path=tmp_path / "life.sqlite3",
                authority_state_path=authority_path,
            ),
        ),
        environment={"TEST_LIFE_EVENT_FENCE": token.fencing_token},
    )
    store = await open_life_event_store(runtime, initialize_schema=True)
    try:
        yield runtime, store, registry, token
    finally:
        await runtime.close()
        try:
            await registry.revoke(token)
        except StaleAuthorityToken:
            pass


def _event(
    identity: str,
    *,
    content: str = "evidence",
    sync_export: bool = False,
    visibility: str = "private",
) -> LifeEvent:
    return LifeEvent(
        event_id=f"event:{identity}",
        sequence=17,
        timestamp="2026-08-04T01:02:03.123456+00:00",
        source="contract.life-event",
        channel=LifeEventChannel.LIFE.value,
        event_type="contract.observation",
        content=content,
        stream_id="stream:contract",
        metadata={
            "sync_export": sync_export,
            "visibility": visibility,
            "contract": True,
        },
        occurrence_id=f"occurrence:{identity}",
        source_instance_id="instance:contract",
    )


class _CopyRegistryStub:
    def __init__(self) -> None:
        self.progress: list[int] = []
        self.conflicts: list[dict[str, Any]] = []

    async def set_progress(
        self,
        token: object,
        *,
        copied_records: int,
    ) -> None:
        del token
        self.progress.append(int(copied_records))

    async def record_conflict(self, token: object, **kwargs: Any) -> None:
        del token
        self.conflicts.append(dict(kwargs))


async def test_life_event_local_contract_preserves_identity_and_atomicity(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (_, store, _, _):
        first = await store.append(_event("a", sync_export=True, visibility="shared"))
        replay = await store.append(_event("a", sync_export=True, visibility="shared"))
        assert first == replay
        assert first.sequence > 0
        assert first.source_sequence == 17
        assert first.recorded_at

        with pytest.raises(LifeEventOccurrenceConflict):
            await store.append(_event("a", content="different"))

        with pytest.raises(LifeEventOccurrenceConflict):
            await store.append_many(
                [_event("rolled-back"), _event("a", content="different")]
            )
        assert [item.occurrence_id for item in await store.read_since(0)] == [
            "occurrence:a"
        ]
        health = await store.health_snapshot()
        assert health["total"] == 1
        assert health["export_outbox"] == {"pending": 1}


async def test_life_event_positions_are_tokens_and_gaps_are_explicit(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store, _, _):
        first = await store.append(_event("first"))
        async with runtime.unit_of_work() as uow:
            await uow.session.execute(
                text(
                    "UPDATE sqlite_sequence SET seq = 20 WHERE name = 'raw_life_events'"
                )
            )
        later = await store.append(_event("later"))
        assert later.sequence == 21
        assert [item.sequence for item in await store.read_since(first.sequence)] == [
            21
        ]

        async with runtime.unit_of_work() as uow:
            await uow.session.execute(
                text(
                    """INSERT INTO raw_event_ledger_meta (
                        meta_key, meta_value, updated_at
                    ) VALUES ('history_floor_position', '20', :updated_at)"""
                ),
                {"updated_at": "2026-08-04T02:00:00+00:00"},
            )
        with pytest.raises(RawEventGapError) as captured:
            await store.read_since(19)
        assert captured.value.earliest_available == 21


async def test_life_event_scan_window_filters_by_time_and_position(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (_, store, _, _):
        first = await store.append(
            replace(
                _event("early"),
                timestamp="2026-08-04T01:00:00+00:00",
            )
        )
        later = await store.append(
            replace(
                _event("late"),
                timestamp="2026-08-04T03:00:00+00:00",
            )
        )
        window = await store.scan_window(
            after_position=first.sequence,
            occurred_after="2026-08-04T02:00:00+00:00",
            limit=10,
        )
        assert [item.occurrence_id for item in window] == [later.occurrence_id]
        newest_first = await store.scan_window(limit=1, descending=True)
        assert [item.occurrence_id for item in newest_first] == [later.occurrence_id]
        bounded = await store.scan_window(
            after_position=0,
            before_position=later.sequence,
            limit=10,
        )
        assert [item.occurrence_id for item in bounded] == [first.occurrence_id]


async def test_life_event_consumer_cursor_is_bounded_revision_cas(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (_, store, _, _):
        event = await store.append(_event("cursor"))
        initial = await store.consumer_cursor("consumer:contract")
        assert (initial.position, initial.revision) == (0, 0)
        committed = await store.commit_consumer_cursor(
            "consumer:contract",
            expected_position=0,
            expected_revision=0,
            through_position=event.sequence,
            metadata={"accepted": True},
        )
        assert (committed.position, committed.revision) == (event.sequence, 1)
        no_op = await store.commit_consumer_cursor(
            "consumer:contract",
            expected_position=event.sequence,
            expected_revision=1,
            through_position=event.sequence,
            metadata={"ignored": True},
        )
        assert no_op == committed
        with pytest.raises(LifeEventConsumerConflict):
            await store.commit_consumer_cursor(
                "consumer:contract",
                expected_position=0,
                expected_revision=0,
                through_position=event.sequence,
            )
        with pytest.raises(LifeEventConsumerConflict, match="exceeds"):
            await store.commit_consumer_cursor(
                "consumer:new",
                expected_position=0,
                expected_revision=0,
                through_position=event.sequence + 1,
            )
        assert (
            await store.commit_consumer_offset(
                "consumer:contract",
                event.sequence,
                metadata={"legacy": True},
            )
            == event.sequence
        )


async def test_life_event_concurrent_cursor_and_database_immutability(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store, _, _):
        event = await store.append(_event("race"))

        async def advance(label: str) -> str:
            try:
                await store.commit_consumer_cursor(
                    "consumer:race",
                    expected_position=0,
                    expected_revision=0,
                    through_position=event.sequence,
                    metadata={"winner": label},
                )
            except LifeEventConsumerConflict:
                return "conflict"
            return "committed"

        outcomes = await asyncio.gather(advance("a"), advance("b"))
        assert sorted(outcomes) == ["committed", "conflict"]

        assert runtime.engine is not None
        with pytest.raises(DBAPIError, match="RawLifeEventImmutable"):
            async with runtime.engine.begin() as connection:
                await connection.execute(
                    text(
                        "UPDATE raw_life_events SET source_event_id = 'forged' "
                        "WHERE occurrence_id = 'occurrence:race'"
                    )
                )
        with pytest.raises(DBAPIError, match="RawLifeEventImmutable"):
            async with runtime.engine.begin() as connection:
                await connection.execute(
                    text(
                        "DELETE FROM raw_life_events "
                        "WHERE occurrence_id = 'occurrence:race'"
                    )
                )


async def test_life_event_restart_and_stale_writer_fencing(tmp_path: Path) -> None:
    async with _local_store(tmp_path) as (_, store, registry, token):
        persisted = await store.append(_event("restart"))
        settings = StorageFactorySettings(
            enabled=True,
            authoritative_backend=BackendKind.LOCAL,
            backend_generation=_generation().generation_id,
            schema_version=1,
            authority_epoch=token.authority_epoch,
            authority_owner_id=token.owner_id,
            fencing_token_env="TEST_LIFE_EVENT_FENCE",
            local=LocalBackendSettings(
                database_path=tmp_path / "life.sqlite3",
                authority_state_path=tmp_path / "authority.json",
            ),
        )
        second_runtime = await open_storage_backend(
            settings,
            environment={"TEST_LIFE_EVENT_FENCE": token.fencing_token},
        )
        second_store = await open_life_event_store(second_runtime)
        try:
            assert await second_store.read_tail(1) == [persisted]
        finally:
            await second_runtime.close()

        await registry.revoke(token)
        with pytest.raises(RuntimeError):
            await store.append(replace(_event("stale"), sequence=18))


async def test_life_event_snapshot_copy_is_idempotent_and_root_verified(
    tmp_path: Path,
) -> None:
    source = RawEventStore(tmp_path / "source")
    source_events = await source.append_many(
        [_event("copy-a"), _event("copy-b"), _event("copy-c")]
    )
    await source.commit_consumer_offset(
        "consumer:copy",
        source_events[-1].sequence,
        metadata={"source": True},
    )
    registry = _CopyRegistryStub()
    token = cast(CopyAuthorityToken, object())
    async with _local_store(tmp_path / "target") as (runtime, target, _, _):
        assert isinstance(target, LifeEventSnapshotImportPort)
        with pytest.raises(RuntimeError, match="candidate-copy"):
            await copy_life_events_from_sqlite(
                source.database_path,
                target,
                copy_registry=cast(MySQLCopyAuthorityRegistry, registry),
                token=token,
                batch_size=2,
            )

        async def candidate_fence(_: object) -> None:
            return None

        async def candidate_validate() -> None:
            return None

        candidate_runtime = StorageBackendRuntime(
            enabled=True,
            backend=runtime.backend,
            backend_identity=runtime.backend_identity,
            generation=None,
            authority_registry=None,
            authority_token=None,
            engine=runtime.engine,
            session_factory=runtime.session_factory,
            _write_fence=candidate_fence,
            _writer_validator=candidate_validate,
            writer_role=StorageWriterRole.CANDIDATE_COPY,
        )
        target = await open_life_event_store(candidate_runtime)
        assert isinstance(target, LifeEventSnapshotImportPort)
        first = await copy_life_events_from_sqlite(
            source.database_path,
            target,
            copy_registry=cast(MySQLCopyAuthorityRegistry, registry),
            token=token,
            batch_size=2,
        )
        second = await copy_life_events_from_sqlite(
            source.database_path,
            target,
            copy_registry=cast(MySQLCopyAuthorityRegistry, registry),
            token=token,
            batch_size=2,
        )
        cursor = await target.consumer_cursor("consumer:copy")
        assert isinstance(target, LifeEventSnapshotSourcePort)
        export_directory = tmp_path / "reverse-export"
        export_report = await export_life_events_to_sqlite(
            target,
            export_directory,
            batch_size=2,
        )
        with pytest.raises(FileExistsError):
            await export_life_events_to_sqlite(target, export_directory)
        async with runtime.unit_of_work() as uow:
            copied_payloads = (
                (
                    await uow.session.execute(
                        text(
                            "SELECT payload_json, payload_hash FROM raw_life_events "
                            "ORDER BY ingest_position"
                        )
                    )
                )
                .mappings()
                .all()
            )
        with sqlite3.connect(source.database_path) as source_db:
            source_payloads = source_db.execute(
                "SELECT payload_json, payload_hash FROM raw_life_events "
                "ORDER BY ingest_position"
            ).fetchall()
        with sqlite3.connect(export_report.database_path) as export_db:
            exported_payloads = export_db.execute(
                "SELECT payload_json, payload_hash FROM raw_life_events "
                "ORDER BY ingest_position"
            ).fetchall()
    assert first == second
    assert first.verified is True
    assert first.copied_count == 3
    assert first.source_root_sha256 == first.target_root_sha256
    assert (cursor.position, cursor.revision) == (source_events[-1].sequence, 1)
    assert registry.conflicts == []
    assert registry.progress[-1] == 3
    assert [tuple(row.values()) for row in copied_payloads] == [
        tuple(row) for row in source_payloads
    ]
    assert exported_payloads == source_payloads
    assert export_report.event_count == 3
    assert export_report.root_sha256 == first.source_root_sha256
    assert not (export_directory / "EXPORT_INCOMPLETE").exists()


def _revisit_chat(
    identity: str,
    when: datetime,
    *,
    stream_id: str = "qq-private",
    owner: str = "chat_global",
    kind: str = "chat.message.received",
) -> LifeEvent:
    return replace(
        _event(identity, content="fixture-chat-body"),
        event_id=f"chat_{identity}",
        channel="chat",
        timestamp=(when - timedelta(hours=1)).isoformat(),
        recorded_at=when.isoformat(),
        event_type=kind,
        stream_id=stream_id,
        source_instance_id=owner,
    )


async def test_silence_revisit_first_wake_is_global_exact_and_pass_rearms(tmp_path: Path) -> None:
    from plugins.life_engine.service.silence_revisit import SILENCE_REVISIT_EVENT, RevisitStore

    now = datetime.fromisoformat("2026-11-21T00:15:00+08:00")
    wait_reason = "独立调度测试原因"
    async with _local_store(tmp_path) as (_, ledger, _, _):
        def restart() -> RevisitStore:
            return RevisitStore(ledger, silence_minutes=30, default_delay_minutes=60, now=lambda: now)

        assert await restart().poll() is None
        old = _revisit_chat("older-private", now - timedelta(minutes=31))
        inbound = _revisit_chat("newer-group", now - timedelta(minutes=29), stream_id="group")
        await ledger.append_many([
            old,
            inbound,
            _revisit_chat("own-reply", now, kind="chat.message.delivery_confirmed"),
            _revisit_chat("other-instance", now, owner="voice_live"),
        ])
        await ledger.append(old)
        assert (await ledger.latest_chat_global_inbound()).occurrence_id == inbound.occurrence_id
        assert await restart().poll() is None

        now += timedelta(minutes=1)
        wake = await restart().poll()
        assert wake is not None and wake.event_type == SILENCE_REVISIT_EVENT
        assert wake.stream_id == "group" and wake.causation_id == inbound.occurrence_id
        assert wake.reply_target is None and "fixture-chat-body" not in wake.content
        assert "30 分钟" in wake.content
        assert f"life-event-occurrence:{inbound.occurrence_id}" in wake.content
        assert all(
            label not in wake.content
            for label in ("距上次实际回望", "这期间的新事件", "本次默认续醒间隔")
        )
        assert now.astimezone(UTC).isoformat(timespec="seconds") in wake.content
        assert (await restart().poll()).occurrence_id == wake.occurrence_id
        assert not await restart().is_current(wake.occurrence_id, stream_id="qq-private")
        assert not await restart().decide(
            wake.occurrence_id, delay_minutes=None, action_id="pre-ack", reason="未见到",
        )

        assert await restart().record_seen(wake.occurrence_id, stream_id="group")
        assert await restart().record_seen(wake.occurrence_id, stream_id="group")
        now += timedelta(minutes=3)
        assert await restart().decide(
            wake.occurrence_id, delay_minutes=None, action_id="pass", reason=wait_reason,
        )
        due = now + timedelta(minutes=60)
        now = due - timedelta(seconds=1)
        assert await restart().decide(
            wake.occurrence_id, delay_minutes=None, action_id="pass", reason=wait_reason,
        )
        assert await restart().poll() is None
        now = due
        second = await restart().poll()
        assert second is not None and second.occurrence_id != wake.occurrence_id
        assert second.correlation_id == wake.correlation_id
        assert second.stream_id == wake.stream_id
        assert datetime.fromisoformat(second.timestamp) == due
        assert wait_reason not in second.content
        turns = list(await ledger.read_tail(10))
        assert sum(event.event_type == SILENCE_REVISIT_EVENT for event in turns) == 2
        assert sum(event.event_type == "chat.silence_revisit.seen" for event in turns) == 1
        decisions = [event for event in turns if event.event_type == "chat.silence_revisit.decided"]
        assert len(decisions) == 1
        assert decisions[0].metadata["delay_minutes"] is None
        assert datetime.fromisoformat(decisions[0].metadata["next_due_at"]) == due


async def test_silence_revisit_delay_replacement_and_new_inbound(tmp_path: Path) -> None:
    from plugins.life_engine.service.silence_revisit import RevisitStore

    now = datetime.fromisoformat("2026-11-21T00:15:00+08:00")
    async with _local_store(tmp_path) as (_, ledger, _, _):
        def restart() -> RevisitStore:
            return RevisitStore(ledger, silence_minutes=30, default_delay_minutes=60, now=lambda: now)

        inbound = _revisit_chat("prior", now - timedelta(minutes=30))
        await ledger.append(inbound)
        first = await restart().poll()
        assert first is not None
        assert await restart().record_seen(first.occurrence_id, stream_id=first.stream_id)
        now += timedelta(minutes=1)
        with pytest.raises(ValueError, match="整数分钟"):
            await restart().decide(
                first.occurrence_id, delay_minutes=True, action_id="bad", reason="值无效",
            )
        assert await restart().decide(
            first.occurrence_id, delay_minutes=2, action_id="delay-first", reason="先等一下",
        )
        now += timedelta(minutes=1)
        assert await restart().decide(
            first.occurrence_id, delay_minutes=5, action_id="delay-last", reason="已提交的新调度选择",
        )
        now += timedelta(minutes=1)
        assert await restart().decide(
            first.occurrence_id, delay_minutes=5, action_id="delay-last", reason="已提交的新调度选择",
        )
        assert await restart().poll() is None
        now += timedelta(minutes=4)
        second = await restart().poll()
        assert second is not None and second.occurrence_id != first.occurrence_id
        assert second.correlation_id == first.correlation_id
        assert "已提交的新调度选择" not in second.content
        assert (await restart().poll()).occurrence_id == second.occurrence_id
        assert await restart().record_seen(second.occurrence_id, stream_id=second.stream_id)
        assert await restart().poll() is None  # the default wait has just started

        newer = _revisit_chat("next", now, stream_id="other-private")
        await ledger.append(newer)
        assert not await restart().is_current(second.occurrence_id, stream_id=second.stream_id)
        assert not await restart().decide(
            second.occurrence_id, delay_minutes=2, action_id="stale", reason="已失效",
        )
        assert await restart().poll() is None
        now += timedelta(minutes=30)
        third = await restart().poll()
        assert third is not None and third.stream_id == "other-private"
        assert third.correlation_id == newer.occurrence_id


@pytest.mark.parametrize("legacy_pass", [False, True], ids=["seen-only", "legacy-stop"])
async def test_silence_revisit_rearms_without_saved_due_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_pass: bool,
) -> None:
    from plugins.life_engine.service.silence_revisit import RevisitStore

    now = datetime.fromisoformat("2026-11-21T00:15:00+08:00")
    async with _local_store(tmp_path) as (_, ledger, _, _):
        def restart() -> RevisitStore:
            return RevisitStore(ledger, silence_minutes=30, default_delay_minutes=47, now=lambda: now)

        await ledger.append(_revisit_chat("before-restart", now - timedelta(minutes=30)))
        store = restart()
        wake = await store.poll()
        assert wake is not None
        now += timedelta(minutes=2)  # The earlier wake timestamp is only the due time.
        assert await store.record_seen(wake.occurrence_id, stream_id=wake.stream_id)
        if legacy_pass:
            now += timedelta(minutes=3)
            append = store._append

            async def append_legacy_pass(session, event, *, advance):
                return await append(
                    session,
                    replace(event, metadata={**event.metadata, "next_due_at": ""}),
                    advance=advance,
                )

            with monkeypatch.context() as patch:
                patch.setattr(store, "_append", append_legacy_pass)
                assert await store.decide(
                    wake.occurrence_id, delay_minutes=None, action_id="legacy-pass", reason="先休息",
                )

        history = list(await ledger.read_tail(10))
        due = now + timedelta(minutes=47)
        now = due - timedelta(seconds=1)
        assert await restart().poll() is None
        now = due + timedelta(days=2)
        resumed = await restart().poll()
        assert resumed is not None and resumed.occurrence_id != wake.occurrence_id
        assert resumed.correlation_id == wake.correlation_id
        assert resumed.metadata["ordinal"] == 2
        assert datetime.fromisoformat(resumed.timestamp) == due
        assert now.astimezone(UTC).isoformat(timespec="seconds") in resumed.content
        assert "默认 47 分钟" not in resumed.content
        assert (await restart().poll()).occurrence_id == resumed.occurrence_id
        assert list(await ledger.read_tail(10)) == [*history, resumed]


async def test_silence_revisit_reflection_is_private_and_idempotent_after_new_inbound(
    tmp_path: Path,
) -> None:
    from plugins.life_engine.service.silence_revisit import RevisitStore

    now = datetime.fromisoformat("2026-11-21T00:15:00+08:00")
    monologue = " 我留意到一件事。\n还有个问题。 "
    focus = "下次看看这件事有没有变化。"

    async with _local_store(tmp_path) as (_, ledger, _, _):
        def restart() -> RevisitStore:
            return RevisitStore(
                ledger, silence_minutes=30, default_delay_minutes=60, now=lambda: now,
            )

        await ledger.append(_revisit_chat("reflection-origin", now - timedelta(minutes=30)))
        wake = await restart().poll()
        assert wake is not None
        assert not await restart().record_reflection(
            wake.occurrence_id, stream_id=wake.stream_id, action_id="before-seen",
            monologue=monologue, next_focus=focus,
        )
        assert await restart().record_seen(wake.occurrence_id, stream_id=wake.stream_id)
        assert not await restart().record_reflection(
            wake.occurrence_id, stream_id="other-stream", action_id="wrong-stream",
            monologue=monologue, next_focus=focus,
        )

        now += timedelta(minutes=1)
        newer = _revisit_chat("reflection-new-inbound", now, stream_id="other-private")
        await ledger.append(newer)
        assert not await restart().is_current(wake.occurrence_id, stream_id=wake.stream_id)
        assert await asyncio.gather(
            restart().record_reflection(
                wake.occurrence_id, stream_id=wake.stream_id, action_id="write",
                monologue=monologue, next_focus=focus,
            ),
            restart().record_reflection(
                wake.occurrence_id, stream_id=wake.stream_id, action_id="retry",
                monologue=monologue, next_focus=focus,
            ),
        ) == [True, True]
        with pytest.raises(ValueError, match="SilenceRevisitReflectionConflict"):
            await restart().record_reflection(
                wake.occurrence_id, stream_id=wake.stream_id, action_id="conflict",
                monologue="尝试替换已经记录的独白。", next_focus=focus,
            )
        notes = [
            event for event in await ledger.read_tail(10)
            if event.event_type == "chat.silence_revisit.reflected"
        ]
        assert len(notes) == 1
        note = notes[0]
        assert note.content == monologue
        assert note.source_instance_id == note.metadata["actor_instance_id"] == "chat_global"
        assert note.causation_id == note.metadata["opportunity_id"] == wake.occurrence_id
        assert note.correlation_id == wake.correlation_id
        assert note.stream_id == wake.stream_id and note.reply_target is None
        assert note.metadata["next_focus"] == focus
        assert note.metadata["action_id"] in {"write", "retry"}

        now += timedelta(minutes=29)
        assert await restart().poll() is None
        now += timedelta(minutes=1)
        fresh_wake = await restart().poll()
        assert fresh_wake is not None
        assert fresh_wake.correlation_id == newer.occurrence_id
        assert fresh_wake.stream_id == newer.stream_id
        assert focus in fresh_wake.content
        assert monologue not in fresh_wake.content


async def test_silence_revisit_missing_reflection_records_technical_status_only(
    tmp_path: Path,
) -> None:
    from plugins.life_engine.service.silence_revisit import RevisitStore

    now = datetime.fromisoformat("2026-11-21T00:15:00+08:00")
    async with _local_store(tmp_path) as (_, ledger, _, _):
        await ledger.append(_revisit_chat("missing-reflection", now - timedelta(minutes=30)))
        revisit = RevisitStore(
            ledger, silence_minutes=30, default_delay_minutes=60, now=lambda: now,
        )
        wake = await revisit.poll()
        assert wake is not None
        kwargs = {"stream_id": wake.stream_id, "reason": "provider_failed"}
        assert await revisit.record_missing_reflection(wake.occurrence_id, **kwargs)
        assert await revisit.record_missing_reflection(wake.occurrence_id, **kwargs)
        assert (await revisit.poll()).occurrence_id == wake.occurrence_id
        assert await revisit.record_seen(wake.occurrence_id, stream_id=wake.stream_id)
        assert await revisit.record_reflection(
            wake.occurrence_id, stream_id=wake.stream_id, action_id="retry-succeeded",
            monologue="现在才有机会写这段独白。",
        )
        assert not await revisit.record_missing_reflection(wake.occurrence_id, **kwargs)
        missing = [
            event for event in await ledger.read_tail(10)
            if event.event_type == "chat.silence_revisit.reflection_missing"
        ]
        assert len(missing) == 1
        assert missing[0].source_instance_id != "chat_global"
        assert missing[0].causation_id == wake.occurrence_id
        assert missing[0].metadata["reason"] == "provider_failed"

        now += timedelta(minutes=59)
        assert await revisit.poll() is None
        now += timedelta(minutes=1)
        next_wake = await revisit.poll()
        assert next_wake is not None and next_wake.metadata["ordinal"] == 2
        assert "上次你想继续留意 无" in next_wake.content


async def test_silence_revisit_publication_serializes_with_inbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.life_engine.service.silence_revisit import RevisitStore

    now = datetime.fromisoformat("2026-11-21T00:15:00+08:00")
    async with _local_store(tmp_path) as (_, ledger, _, _):
        await ledger.append(_revisit_chat("due", now - timedelta(minutes=30)))
        newer = _revisit_chat("new-racing", now)
        append_one = ledger._append_one
        reached_append = asyncio.Event()
        release_append = asyncio.Event()

        async def pause_inbound(session, event, *, database_now):
            if event.occurrence_id == newer.occurrence_id:
                reached_append.set()
                await release_append.wait()
            return await append_one(session, event, database_now=database_now)

        monkeypatch.setattr(ledger, "_append_one", pause_inbound)
        revisit = RevisitStore(ledger, silence_minutes=30, default_delay_minutes=60, now=lambda: now)
        async with asyncio.TaskGroup() as group:
            writing = group.create_task(ledger.append(newer))
            await asyncio.wait_for(reached_append.wait(), timeout=5)
            polling = group.create_task(revisit.poll())
            release_append.set()
        assert writing.result().occurrence_id == newer.occurrence_id
        assert polling.result() is None


@pytest.mark.parametrize("received_in_block", [False, True])
async def test_silence_revisit_opening_defers_once_and_respects_new_ingress(
    tmp_path: Path, received_in_block: bool,
) -> None:
    from plugins.life_engine.service.opportunity_windows import DailyWindows
    from plugins.life_engine.service.silence_revisit import SILENCE_REVISIT_EVENT, RevisitStore

    now = datetime.fromisoformat("2026-11-21T23:05:00+08:00")
    opening = datetime.fromisoformat("2026-11-22T08:00:00+08:00")
    blocked = DailyWindows("Asia/Shanghai", ("23:00-08:00",))
    async with _local_store(tmp_path) as (_, ledger, _, _):
        def restart() -> RevisitStore:
            return RevisitStore(
                ledger, silence_minutes=30, default_delay_minutes=60,
                now=lambda: now, blocked_windows=blocked,
            )

        inbound = _revisit_chat("before-overnight-block", now - timedelta(minutes=31))
        await ledger.append(inbound)
        assert await restart().poll() is None
        now = opening - timedelta(minutes=10)
        assert await restart().poll() is None
        if received_in_block:
            inbound = _revisit_chat("received-near-opening", now, stream_id="later")
            await ledger.append(inbound)
        now = opening - timedelta(seconds=1)
        assert await restart().poll() is None
        assert not any(event.event_type == SILENCE_REVISIT_EVENT for event in await ledger.read_tail(10))

        due = opening
        now = opening
        if received_in_block:
            assert await restart().poll() is None
            due = opening + timedelta(minutes=20)
            now = due
        wake = await restart().poll()
        assert wake is not None
        assert datetime.fromisoformat(wake.timestamp) == due
        assert wake.correlation_id == inbound.occurrence_id
        assert wake.stream_id == inbound.stream_id
        assert (await restart().poll()).occurrence_id == wake.occurrence_id
        assert await restart().record_seen(wake.occurrence_id, stream_id=wake.stream_id)
        assert await restart().poll() is None
        assert sum(event.event_type == SILENCE_REVISIT_EVENT for event in await ledger.read_tail(10)) == 1


async def test_pending_silence_revisit_stops_at_block_boundary_without_recreating_event(
    tmp_path: Path,
) -> None:
    from plugins.life_engine.service.opportunity_windows import DailyWindows
    from plugins.life_engine.service.silence_revisit import RevisitStore

    now = datetime.fromisoformat("2026-11-21T23:59:59+08:00")
    blocked = DailyWindows("Asia/Shanghai", ("00:00-08:00",))
    async with _local_store(tmp_path) as (_, ledger, _, _):
        def restart() -> RevisitStore:
            return RevisitStore(
                ledger, silence_minutes=30, default_delay_minutes=60,
                now=lambda: now, blocked_windows=blocked,
            )

        await ledger.append(_revisit_chat("before-midnight", now - timedelta(minutes=31)))
        wake = await restart().poll()
        assert wake is not None
        assert await restart().is_current(wake.occurrence_id, stream_id=wake.stream_id, require_pending=True)

        now += timedelta(seconds=1)
        assert await restart().poll() is None
        assert not await restart().is_current(wake.occurrence_id, stream_id=wake.stream_id, require_pending=True)
        assert await restart().is_current(wake.occurrence_id, stream_id=wake.stream_id)
        now += timedelta(hours=8)
        assert await restart().poll() == wake
        assert await restart().is_current(wake.occurrence_id, stream_id=wake.stream_id, require_pending=True)


async def test_silence_revisit_in_flight_delivery_can_finish_during_block(tmp_path: Path) -> None:
    from plugins.life_engine.service.opportunity_windows import DailyWindows
    from plugins.life_engine.service.silence_revisit import RevisitStore

    now = datetime.fromisoformat("2026-11-21T23:59:59+08:00")
    blocked = DailyWindows("Asia/Shanghai", ("00:00-08:00",))
    async with _local_store(tmp_path) as (_, ledger, _, _):
        revisit = RevisitStore(
            ledger, silence_minutes=30, default_delay_minutes=60,
            now=lambda: now, blocked_windows=blocked,
        )
        await ledger.append(_revisit_chat("in-flight-before-midnight", now - timedelta(minutes=31)))
        wake = await revisit.poll()
        assert wake is not None
        now += timedelta(seconds=1)
        assert await revisit.record_seen(wake.occurrence_id, stream_id=wake.stream_id)
        assert await revisit.decide(
            wake.occurrence_id, delay_minutes=3, action_id="wait", reason="finished model request",
        )
        assert await revisit.poll() is None

        now += timedelta(hours=8)
        resumed = await revisit.poll()
        assert resumed is not None
        assert resumed.metadata["ordinal"] == 2
        assert datetime.fromisoformat(resumed.timestamp) == now
