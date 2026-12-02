"""Contract tests for selected technical runtime state and event storage."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError, PendingRollbackError

from plugins.life_engine.service.event_bus import LifeEvent, LifeEventChannel
from plugins.life_engine.storage.authority import (
    FileAuthorityRegistry,
    StaleAuthorityToken,
)
from plugins.life_engine.storage.contracts import (
    ManagedSingletonWriterClaimLost,
    StorageBackendRuntime,
    StorageRuntimeClosed,
    StorageRuntimeError,
)
from plugins.life_engine.storage.event_adapters import SQLLifeEventStore
from plugins.life_engine.storage.event_contracts import LifeEventConsumerConflict
from plugins.life_engine.storage.event_factory import open_life_event_store
from plugins.life_engine.storage.factory import (
    LocalBackendSettings,
    StorageFactorySettings,
    open_storage_backend,
)
from plugins.life_engine.storage.models import (
    BackendGeneration,
    BackendKind,
    GenerationStatus,
)
from plugins.life_engine.storage.runtime_adapters import (
    SQLRuntimeStateStore,
    commit_heartbeat_session_and_cursor,
)
from plugins.life_engine.storage.runtime_contracts import (
    RuntimeEventConflict,
    RuntimeStateConflict,
    RuntimeStateStorePort,
)
from plugins.life_engine.storage.runtime_factory import open_runtime_state_store
from plugins.life_engine.storage.writer_claims import (
    SingletonWriterClaim,
    SingletonWriterClaimConflict,
    SingletonWriterClaimLost,
)


def _generation() -> BackendGeneration:
    return BackendGeneration(
        generation_id="runtime-state-local-v1",
        backend=BackendKind.LOCAL,
        schema_version=1,
        source_snapshot_sha256="1" * 64,
        root_hashes={"runtime_state": "2" * 64},
        frontiers={"runtime_state": 0},
        created_at="2026-08-06T00:00:00+00:00",
        verified_at="2026-08-06T00:01:00+00:00",
        status=GenerationStatus.VERIFIED,
    )


@asynccontextmanager
async def _local_store(
    tmp_path: Path,
) -> AsyncIterator[tuple[StorageBackendRuntime, RuntimeStateStorePort]]:
    authority_path = tmp_path / "authority.json"
    registry = FileAuthorityRegistry(authority_path)
    generation = _generation()
    await registry.register_generation(generation)
    token = await registry.activate_generation(
        generation.generation_id,
        expected_epoch=0,
        owner_id="runtime-state-contract",
        lease_seconds=300,
        confirm_previous_writers_stopped=True,
    )
    runtime = await open_storage_backend(
        StorageFactorySettings(
            enabled=True,
            authoritative_backend=BackendKind.LOCAL,
            backend_generation=generation.generation_id,
            schema_version=1,
            authority_epoch=token.authority_epoch,
            authority_owner_id=token.owner_id,
            fencing_token_env="TEST_RUNTIME_STATE_FENCE",
            local=LocalBackendSettings(
                database_path=tmp_path / "life.sqlite3",
                authority_state_path=authority_path,
            ),
        ),
        environment={"TEST_RUNTIME_STATE_FENCE": token.fencing_token},
    )
    store = await open_runtime_state_store(runtime, initialize_schema=True)
    try:
        yield runtime, store
    finally:
        await runtime.close()
        try:
            await registry.revoke(token)
        except StaleAuthorityToken:
            pass


@pytest.mark.asyncio
async def test_heartbeat_session_write_rolls_back_on_stale_consumer_cursor(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, states):
        events = await open_life_event_store(runtime, initialize_schema=True)
        assert isinstance(states, SQLRuntimeStateStore)
        assert isinstance(events, SQLLifeEventStore)

        event = await events.append(
            LifeEvent(
                event_id="event:heartbeat",
                sequence=1,
                timestamp="2026-08-04T01:02:03.123456+00:00",
                source="contract.heartbeat",
                channel=LifeEventChannel.LIFE.value,
                event_type="contract.observation",
                content="hello",
                stream_id="stream:contract",
                metadata={},
                occurrence_id="occurrence:heartbeat",
                source_instance_id="instance:contract",
            )
        )
        original = await states.put_state(
            namespace="life_heartbeat.rolling_context",
            state_key="subconscious",
            expected_revision=0,
            schema_version=1,
            payload={"payloads": []},
        )
        original_cursor = await events.consumer_cursor("life_engine_heartbeat_raw:v1")
        state_write = {
            "namespace": original.namespace,
            "state_key": original.state_key,
            "expected_revision": original.revision,
            "schema_version": 2,
            "payload": {"payloads": [{"role": "user", "content": ["hello"]}]},
        }
        cursor_write = {
            "expected_position": original_cursor.position,
            "expected_revision": original_cursor.revision,
            "through_position": event.sequence,
            "metadata": {"checkpoint": "exact_page_delivery"},
        }

        receipt_write = {
            "namespace": "life.personal_opportunity.delivery",
            "state_key": "synthetic-appointment",
            "expected_revision": 0,
            "schema_version": 1,
            "payload": {"target": "heartbeat"},
        }

        with pytest.raises(LifeEventConsumerConflict):
            await commit_heartbeat_session_and_cursor(
                states,
                events,
                state_write=state_write,
                consumer_id=original_cursor.consumer_id,
                cursor_write={**cursor_write, "expected_revision": 1},
                receipt_writes=(receipt_write,),
            )

        assert await states.get_state(original.namespace, original.state_key) == original
        assert await events.consumer_cursor(original_cursor.consumer_id) == original_cursor

        assert await states.get_state(
            receipt_write["namespace"], receipt_write["state_key"]
        ) is None

        state, cursor = await commit_heartbeat_session_and_cursor(
            states,
            events,
            state_write=state_write,
            consumer_id=original_cursor.consumer_id,
            cursor_write=cursor_write,
            receipt_writes=(receipt_write,),
        )

        assert state.revision == original.revision + 1
        assert state.schema_version == 2
        assert state.payload == state_write["payload"]
        assert cursor.position == event.sequence
        assert cursor.revision == original_cursor.revision + 1
        assert await states.get_state(original.namespace, original.state_key) == state
        assert await events.consumer_cursor(original_cursor.consumer_id) == cursor

        acknowledgment = await states.get_state(
            receipt_write["namespace"], receipt_write["state_key"],
        )
        assert acknowledgment.payload == receipt_write["payload"]


@pytest.mark.asyncio
async def test_runtime_state_uses_exact_revision_cas(tmp_path: Path) -> None:
    async with _local_store(tmp_path) as (_, store):
        assert await store.get_state("life_chatter", "chat_global") is None

        first = await store.put_state(
            namespace="life_chatter",
            state_key="chat_global",
            expected_revision=0,
            schema_version=2,
            payload={"payloads": [{"role": "user", "content": ["hello"]}]},
        )
        assert first.revision == 1
        assert (await store.get_state("life_chatter", "chat_global")) == first

        second = await store.put_state(
            namespace="life_chatter",
            state_key="chat_global",
            expected_revision=1,
            schema_version=2,
            payload={"payloads": [{"role": "assistant", "content": ["hi"]}]},
        )
        assert second.revision == 2

        with pytest.raises(RuntimeStateConflict, match="expected=1:actual=2"):
            await store.put_state(
                namespace="life_chatter",
                state_key="chat_global",
                expected_revision=1,
                schema_version=2,
                payload={"payloads": []},
            )


@pytest.mark.asyncio
async def test_runtime_failed_write_preserves_original_dbapi_without_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        original = OperationalError(
            "SELECT CURRENT_TIMESTAMP(6)",
            {},
            RuntimeError("connection invalidated during runtime state write"),
        )
        clear_calls = 0

        async def fail_database_now(_session: object) -> None:
            raise original

        async def forbidden_clear(_runtime: object, _session: object) -> None:
            nonlocal clear_calls
            clear_calls += 1
            raise PendingRollbackError("secondary cleanup masked primary error")

        monkeypatch.setattr(store, "_database_now", fail_database_now)
        monkeypatch.setattr(
            type(runtime),
            "clear_singleton_writer_write",
            forbidden_clear,
        )

        with pytest.raises(OperationalError) as raised:
            await store.put_state(
                namespace="life_chatter",
                state_key="chat_global",
                expected_revision=0,
                schema_version=2,
                payload={"heartbeat_count": 1},
            )

        assert raised.value is original
        assert clear_calls == 0
        assert await store.get_state("life_chatter", "chat_global") is None


@pytest.mark.asyncio
async def test_runtime_cancelled_write_does_not_run_cleanup_sql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        clear_calls = 0

        async def cancel_database_now(_session: object) -> None:
            raise asyncio.CancelledError

        async def forbidden_clear(_runtime: object, _session: object) -> None:
            nonlocal clear_calls
            clear_calls += 1

        monkeypatch.setattr(store, "_database_now", cancel_database_now)
        monkeypatch.setattr(
            type(runtime),
            "clear_singleton_writer_write",
            forbidden_clear,
        )

        with pytest.raises(asyncio.CancelledError):
            await store.put_state(
                namespace="life_chatter",
                state_key="chat_global",
                expected_revision=0,
                schema_version=2,
                payload={"heartbeat_count": 1},
            )

        assert clear_calls == 0
        assert await store.get_state("life_chatter", "chat_global") is None


@pytest.mark.asyncio
async def test_runtime_unclaimed_success_skips_redundant_tail_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        clear_calls = 0

        async def unexpected_clear(_runtime: object, _session: object) -> None:
            nonlocal clear_calls
            clear_calls += 1

        monkeypatch.setattr(
            type(runtime),
            "clear_singleton_writer_write",
            unexpected_clear,
        )
        record = await store.put_state(
            namespace="life_chatter",
            state_key="chat_global",
            expected_revision=0,
            schema_version=2,
            payload={"heartbeat_count": 1},
        )

        assert record.revision == 1
        assert clear_calls == 0


@pytest.mark.asyncio
async def test_runtime_claimed_success_clears_once_and_clear_failure_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        claim = await runtime.acquire_singleton_writer(
            namespace="life_engine.runtime_context",
            state_key="global",
            owner_instance_id="runtime-cleanup-contract",
            lease_seconds=30,
        )
        original_clear = type(runtime).clear_singleton_writer_write
        clear_calls = 0

        async def fail_clear(_runtime: object, session: object) -> None:
            nonlocal clear_calls
            clear_calls += 1
            raise OperationalError(
                "DELETE runtime_singleton_writer_bindings",
                {},
                RuntimeError("cleanup connection lost"),
            )

        monkeypatch.setattr(
            type(runtime),
            "clear_singleton_writer_write",
            fail_clear,
        )
        with pytest.raises(OperationalError, match="cleanup connection lost"):
            await store.put_state(
                namespace=claim.namespace,
                state_key=claim.state_key,
                expected_revision=0,
                schema_version=2,
                payload={"heartbeat_count": 1},
                writer_claim=claim,
            )
        assert clear_calls == 1
        monkeypatch.setattr(
            type(runtime),
            "clear_singleton_writer_write",
            original_clear,
        )
        assert await store.get_state(claim.namespace, claim.state_key) is None

        async def count_clear(runtime_instance: object, session: object) -> None:
            nonlocal clear_calls
            clear_calls += 1
            await original_clear(runtime_instance, session)  # type: ignore[arg-type]

        monkeypatch.setattr(
            type(runtime),
            "clear_singleton_writer_write",
            count_clear,
        )
        record = await store.put_state(
            namespace=claim.namespace,
            state_key=claim.state_key,
            expected_revision=0,
            schema_version=2,
            payload={"heartbeat_count": 2},
            writer_claim=claim,
        )
        assert record.revision == 1
        assert clear_calls == 2


@pytest.mark.asyncio
async def test_runtime_events_are_idempotent_and_conflict_on_different_bytes(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (_, store):
        first = await store.append_event(
            namespace="autonomy.lifecycle",
            occurrence_id="autonomy:occurrence:1",
            event_kind="intent.scheduled",
            payload={"intent_id": "intent-1", "status": "scheduled"},
            occurred_at="2026-08-06T01:02:03.123456+00:00",
        )
        replay = await store.append_event(
            namespace="autonomy.lifecycle",
            occurrence_id="autonomy:occurrence:1",
            event_kind="intent.scheduled",
            payload={"intent_id": "intent-1", "status": "scheduled"},
            occurred_at="2026-08-06T01:02:03.123456+00:00",
        )
        assert replay == first
        assert await store.read_events("autonomy.lifecycle") == [first]

        with pytest.raises(RuntimeEventConflict, match="OccurrenceConflict"):
            await store.append_event(
                namespace="autonomy.lifecycle",
                occurrence_id="autonomy:occurrence:1",
                event_kind="intent.scheduled",
                payload={"intent_id": "intent-1", "status": "cancelled"},
                occurred_at="2026-08-06T01:02:03.123456+00:00",
            )


@pytest.mark.asyncio
async def test_runtime_store_fails_after_owned_runtime_closes(tmp_path: Path) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        await runtime.close()
        with pytest.raises(StorageRuntimeClosed):
            await store.get_state("life_chatter", "chat_global")


@pytest.mark.asyncio
async def test_singleton_claim_fences_runtime_state_and_identifies_owner(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        claim = await runtime.acquire_singleton_writer(
            namespace="life_engine.runtime_context",
            state_key="global",
            owner_instance_id="host-a:pid-100:boot-a",
            lease_seconds=30,
        )
        assert claim.owner_instance_id == "host-a:pid-100:boot-a"
        assert claim.lease_epoch == 1
        assert "fencing_token" not in repr(claim)

        first = await store.put_state(
            namespace=claim.namespace,
            state_key=claim.state_key,
            expected_revision=0,
            schema_version=2,
            payload={"heartbeat_count": 1},
            writer_claim=claim,
        )
        assert first.revision == 1

        with pytest.raises(SingletonWriterClaimLost, match="ClaimRequired"):
            await store.put_state(
                namespace=claim.namespace,
                state_key=claim.state_key,
                expected_revision=1,
                schema_version=2,
                payload={"heartbeat_count": 2},
            )

        with pytest.raises(
            SingletonWriterClaimConflict,
            match="owner=host-a:pid-100:boot-a:epoch=1",
        ):
            await runtime._singleton_writer_claims.acquire(
                namespace=claim.namespace,
                state_key=claim.state_key,
                owner_instance_id="host-b:pid-200:boot-b",
                lease_seconds=30,
            )

        assert await runtime.release_singleton_writer(claim) is True
        with pytest.raises(SingletonWriterClaimLost, match="ClaimLost"):
            await store.put_state(
                namespace=claim.namespace,
                state_key=claim.state_key,
                expected_revision=1,
                schema_version=2,
                payload={"heartbeat_count": 2},
                writer_claim=claim,
            )

        takeover = await runtime.acquire_singleton_writer(
            namespace=claim.namespace,
            state_key=claim.state_key,
            owner_instance_id="host-b:pid-200:boot-b",
            lease_seconds=30,
        )
        assert takeover.lease_epoch == 2
        second = await store.put_state(
            namespace=takeover.namespace,
            state_key=takeover.state_key,
            expected_revision=1,
            schema_version=2,
            payload={"heartbeat_count": 2},
            writer_claim=takeover,
        )
        assert second.revision == 2


@pytest.mark.asyncio
async def test_runtime_authority_renewal_renews_managed_singleton_claim(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        claim = await runtime.acquire_singleton_writer(
            namespace="life_engine.runtime_context",
            state_key="global",
            owner_instance_id="host-a:pid-100:boot-a",
            lease_seconds=30,
        )
        await runtime.renew_authority(lease_seconds=300)

        # The consumer can keep its opaque original token snapshot; renewal
        # changes only the database-time lease_until value, not its identity.
        record = await store.put_state(
            namespace=claim.namespace,
            state_key=claim.state_key,
            expected_revision=0,
            schema_version=2,
            payload={"heartbeat_count": 1},
            writer_claim=claim,
        )
        assert record.revision == 1
        health = await runtime._singleton_writer_claims.health_snapshot()
        assert health["known_claim_count"] == 1
        assert health["live_claim_count"] == 1


@pytest.mark.asyncio
async def test_managed_claim_renewal_preserves_transient_connectivity_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _local_store(tmp_path) as (runtime, _store):
        claim = await runtime.acquire_singleton_writer(
            namespace="life_engine.learning",
            state_key="selected_persistence",
            owner_instance_id="host-a:pid-100:boot-a",
            lease_seconds=30,
        )
        claim_store = runtime._singleton_writer_claims
        assert claim_store is not None
        original = OperationalError(
            "UPDATE runtime_singleton_writer_claims",
            {},
            RuntimeError("temporary connection loss"),
        )

        async def fail_renew(
            renewed_claim: object,
            *,
            lease_seconds: int,
        ) -> object:
            assert renewed_claim == claim
            assert lease_seconds == 30
            raise original

        monkeypatch.setattr(claim_store, "renew", fail_renew)

        with pytest.raises(OperationalError) as raised:
            await runtime.renew_authority(lease_seconds=300)

        assert raised.value is original
        assert runtime.authority_token is not None
        assert (
            runtime._managed_singleton_claims[(claim.namespace, claim.state_key)][0]
            == claim
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_type",
    [SingletonWriterClaimLost, SingletonWriterClaimConflict],
)
async def test_managed_claim_renewal_reports_exact_positive_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[Exception],
) -> None:
    release_calls = 0
    async with _local_store(tmp_path) as (runtime, _store):
        claim = await runtime.acquire_singleton_writer(
            namespace="life_engine.learning",
            state_key="selected_persistence",
            owner_instance_id="host-a:pid-100:boot-a",
            lease_seconds=30,
        )
        claim_store = runtime._singleton_writer_claims
        assert claim_store is not None
        original = failure_type("database-time exact claim rejected")
        other_claim = await runtime.acquire_singleton_writer(
            namespace="life_engine.runtime_context",
            state_key="global",
            owner_instance_id="host-a:pid-100:boot-a",
            lease_seconds=30,
        )

        async def fail_renew(
            renewed_claim: object,
            *,
            lease_seconds: int,
        ) -> object:
            assert lease_seconds == 30
            if renewed_claim == claim:
                raise original
            return renewed_claim

        async def count_release(released_claim: object) -> bool:
            nonlocal release_calls
            release_calls += 1
            assert released_claim == claim
            return True

        monkeypatch.setattr(claim_store, "renew", fail_renew)
        monkeypatch.setattr(claim_store, "release", count_release)

        with pytest.raises(ManagedSingletonWriterClaimLost) as raised:
            await runtime.renew_authority(lease_seconds=300)

        failure = raised.value
        assert failure.__cause__ is original
        assert failure.claim == claim
        assert failure.generation_id == claim.generation_id
        assert failure.namespace == claim.namespace
        assert failure.state_key == claim.state_key
        assert failure.owner_instance_id == claim.owner_instance_id
        assert failure.lease_epoch == claim.lease_epoch
        assert failure.failure_type == failure_type.__name__
        assert claim.fencing_token not in str(failure)
        assert runtime.authority_token is not None
        assert runtime.invalidate_managed_singleton_writer(failure.claim) is True
        assert runtime.invalidate_managed_singleton_writer(failure.claim) is False
        assert (
            runtime._managed_singleton_claims[
                (other_claim.namespace, other_claim.state_key)
            ][0]
            == other_claim
        )
        assert runtime.invalidate_managed_singleton_writer(other_claim) is True
        assert release_calls == 0

    assert release_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_waiter", [False, True], ids=["normal", "cancelled-waiter"])
async def test_snapshot_release_waits_for_inflight_renewal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_waiter: bool,
) -> None:
    """A completed renewal must not strand the snapshot writer's original handle."""
    async with _local_store(tmp_path) as (runtime, _store):
        claim = await runtime.acquire_singleton_writer(
            namespace="life_chatter.rolling_context",
            state_key="chat_global",
            owner_instance_id="writer-a",
            lease_seconds=30,
        )
        claims = runtime._singleton_writer_claims
        assert claims is not None
        db_renew, db_release = claims.renew, claims.release
        renewal_started, finish_renewal = asyncio.Event(), asyncio.Event()
        release_started = asyncio.Event()
        db_operations: list[str] = []

        async def renew(
            handle: SingletonWriterClaim, *, lease_seconds: int,
        ) -> SingletonWriterClaim:
            renewal_started.set()
            await finish_renewal.wait()
            renewed = await db_renew(handle, lease_seconds=lease_seconds)
            db_operations.append("renewed")
            return renewed

        async def release(handle: SingletonWriterClaim) -> bool:
            db_operations.append("releasing")
            return await db_release(handle)

        async def finish_snapshot() -> bool:
            release_started.set()
            return await runtime.release_singleton_writer(claim)

        monkeypatch.setattr(claims, "renew", renew)
        monkeypatch.setattr(claims, "release", release)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            group.create_task(runtime._renew_managed_singleton_writers())
            await renewal_started.wait()
            release_task = group.create_task(finish_snapshot())
            await release_started.wait()
            if cancel_waiter:
                release_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await release_task
            finish_renewal.set()

        if cancel_waiter:
            # The snapshot owner has exited. Only the scheduled sweep remains.
            await runtime._renew_managed_singleton_writers()
        else:
            assert release_task.result() is True
        assert db_operations == ["renewed", "releasing"]
        assert (await claims.health_snapshot())["live_claim_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("reacquire", [False, True], ids=["released", "replaced"])
async def test_queued_renewal_skips_retired_epoch_without_blocking_other_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reacquire: bool,
) -> None:
    async with _local_store(tmp_path) as (runtime, _store):
        async def acquire(key: str) -> SingletonWriterClaim:
            return await runtime.acquire_singleton_writer(
                namespace="life_chatter.rolling_context",
                state_key=key,
                owner_instance_id="writer-a",
                lease_seconds=30,
            )

        original = await acquire("chat_global")
        independent = await acquire("other")
        claims = runtime._singleton_writer_claims
        assert claims is not None
        db_renew, db_release = claims.renew, claims.release
        release_started, finish_release = asyncio.Event(), asyncio.Event()
        independent_renewal = asyncio.Event()
        renewed_handles: list[SingletonWriterClaim] = []

        async def release(handle: SingletonWriterClaim) -> bool:
            released = await db_release(handle)
            if handle == original and not release_started.is_set():
                release_started.set()
                await finish_release.wait()
            return released

        async def renew(
            handle: SingletonWriterClaim, *, lease_seconds: int,
        ) -> SingletonWriterClaim:
            renewed_handles.append(handle)
            if handle.state_key == independent.state_key:
                independent_renewal.set()
            return await db_renew(handle, lease_seconds=lease_seconds)

        monkeypatch.setattr(claims, "release", release)
        monkeypatch.setattr(claims, "renew", renew)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            release_task = group.create_task(runtime.release_singleton_writer(original))
            await release_started.wait()
            # Queue reacquisition before the sweep for the retiring lease epoch.
            replacement = group.create_task(acquire("chat_global")) if reacquire else None
            group.create_task(runtime._renew_managed_singleton_writers())
            # The independent key can reach the DB with the release still in flight.
            # Its entry also proves the sweep has already taken its claim snapshot.
            await independent_renewal.wait()
            finish_release.set()

        assert release_task.result() is True
        assert renewed_handles == [independent]
        if replacement is not None:
            new_claim = replacement.result()
            assert new_claim.lease_epoch > original.lease_epoch
            assert await runtime.release_singleton_writer(original) is False
            with pytest.raises(StorageRuntimeError, match="not managed locally"):
                await runtime.renew_singleton_writer(original, lease_seconds=30)
            assert renewed_handles == [independent]
            assert await runtime.release_singleton_writer(new_claim) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
@pytest.mark.parametrize("recover_via", ["sweep", "acquire"])
async def test_uncertain_release_is_retried_without_reviving_finished_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    committed: bool,
    recover_via: str,
) -> None:
    async with _local_store(tmp_path) as (runtime, _store):
        async def acquire() -> SingletonWriterClaim:
            return await runtime.acquire_singleton_writer(
                namespace="life_chatter.rolling_context",
                state_key="chat_global",
                owner_instance_id="writer-a",
                lease_seconds=30,
            )

        old = await acquire()
        claims = runtime._singleton_writer_claims
        assert claims is not None
        db_release = claims.release
        release_attempts: list[SingletonWriterClaim] = []

        async def release(handle: SingletonWriterClaim) -> bool:
            release_attempts.append(handle)
            if len(release_attempts) == 1:
                if committed:
                    assert await db_release(handle)
                raise OperationalError("release", {}, OSError("lost DB connection"))
            return await db_release(handle)

        async def unexpected_renew(
            handle: SingletonWriterClaim, *, lease_seconds: int,
        ) -> None:
            pytest.fail("the business owner already gave up this lease")

        monkeypatch.setattr(claims, "renew", unexpected_renew)
        monkeypatch.setattr(claims, "release", release)
        with pytest.raises(OperationalError):
            await runtime.release_singleton_writer(old)
        with pytest.raises(StorageRuntimeError, match="not managed locally"):
            await runtime.renew_singleton_writer(old, lease_seconds=30)

        if recover_via == "sweep":
            await runtime._renew_managed_singleton_writers()
            assert release_attempts == [old, old]
            assert (await claims.health_snapshot())["live_claim_count"] == 0
        new = await acquire()
        assert release_attempts == [old, old]
        assert new.lease_epoch > old.lease_epoch
        assert await runtime.release_singleton_writer(old) is False
        assert await runtime.release_singleton_writer(new) is True


@pytest.mark.asyncio
async def test_managed_claim_invalidation_rejects_stale_snapshot(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, _store):
        original = await runtime.acquire_singleton_writer(
            namespace="life_engine.learning",
            state_key="selected_persistence",
            owner_instance_id="host-a:pid-100:boot-a",
            lease_seconds=30,
        )
        renewed = await runtime.renew_singleton_writer(
            original,
            lease_seconds=60,
        )

        assert runtime.invalidate_managed_singleton_writer(original) is False
        assert runtime.invalidate_managed_singleton_writer(renewed) is True


@pytest.mark.asyncio
async def test_managed_claim_renewal_propagates_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _local_store(tmp_path) as (runtime, _store):
        claim = await runtime.acquire_singleton_writer(
            namespace="life_engine.learning",
            state_key="selected_persistence",
            owner_instance_id="host-a:pid-100:boot-a",
            lease_seconds=30,
        )
        claim_store = runtime._singleton_writer_claims
        assert claim_store is not None

        async def cancel_renew(
            renewed_claim: object,
            *,
            lease_seconds: int,
        ) -> object:
            assert renewed_claim == claim
            assert lease_seconds == 30
            raise asyncio.CancelledError

        monkeypatch.setattr(claim_store, "renew", cancel_renew)

        with pytest.raises(asyncio.CancelledError):
            await runtime.renew_authority(lease_seconds=300)

        assert (
            runtime._managed_singleton_claims[(claim.namespace, claim.state_key)][0]
            == claim
        )


@pytest.mark.asyncio
async def test_managed_claim_renewal_accepts_same_epoch_after_registry_roll(
    tmp_path: Path,
) -> None:
    """后台续期循环(_renew_managed_singleton_writers)每次 renew 会把注册表
    对象替换为新 lease_until 的副本（frozen dataclass 字段比较不相等）。持有
    方持有的同 epoch/token 旧引用再 renew 必须成功（fencing 校验保证安全），
    而不是误判 "not managed locally" 后 re-acquire 又撞 "already managed"。
    回归锚点：2026-08-13 14:31 线上 renew not-managed + acquire already-managed
    连环报错。"""

    async with _local_store(tmp_path) as (runtime, _store):
        original = await runtime.acquire_singleton_writer(
            namespace="life_engine.learning",
            state_key="selected_persistence",
            owner_instance_id="host-a:pid-100:boot-a",
            lease_seconds=30,
        )
        # 模拟后台续期循环把注册表对象替换为新 lease_until 副本
        await runtime._renew_managed_singleton_writers()
        registry_claim = runtime._managed_singleton_claims[
            (original.namespace, original.state_key)
        ][0]
        assert registry_claim != original  # frozen dataclass 字段比较不相等

        # 持有方用旧引用 renew：必须成功（修复前抛 not managed locally）
        renewed = await runtime.renew_singleton_writer(
            original,
            lease_seconds=30,
        )
        assert renewed is not None
        assert renewed.lease_epoch == original.lease_epoch
        # 注册表已滚动到 renewed
        assert (
            runtime._managed_singleton_claims[
                (original.namespace, original.state_key)
            ][0]
            == renewed
        )


@pytest.mark.asyncio
async def test_runtime_exposes_trigger_binding_without_claim_store_access(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, _store):
        claim = await runtime.acquire_singleton_writer(
            namespace="life_engine.learning",
            state_key="selected_persistence",
            owner_instance_id="host-a:pid-100:boot-a",
            lease_seconds=30,
        )
        async with runtime.unit_of_work(writer_claim=claim) as uow:
            await runtime.bind_singleton_writer_write(uow.session, claim)
            await runtime.clear_singleton_writer_write(uow.session)

        assert await runtime.release_singleton_writer(claim) is True
        async with runtime.unit_of_work() as uow:
            with pytest.raises(SingletonWriterClaimLost, match="ClaimLost"):
                await runtime.bind_singleton_writer_write(uow.session, claim)
