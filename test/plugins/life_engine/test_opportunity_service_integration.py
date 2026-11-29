"""Lightweight integration contracts; no running service or real database."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.opportunity.execution_context import (
    bind_capability_execution,
    current_capability_execution,
)
from plugins.life_engine.opportunity.legacy_gate import require_optional_capability
from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.service.core import LifeEngineService
from plugins.life_engine.storage.opportunity_contracts import ProviderStatus


def _service(*, managed: bool = True, enabled: bool = True):
    state = SimpleNamespace(installed=enabled, enabled=enabled)
    binding = SimpleNamespace(
        status=ProviderStatus.ENABLED if enabled else ProviderStatus.PAUSED
    )
    return SimpleNamespace(
        opportunity_managed=managed,
        _opportunity_runtime=SimpleNamespace(
            stores=SimpleNamespace(
                authority=SimpleNamespace(
                    get_provider=AsyncMock(return_value=binding),
                    get_opportunity=AsyncMock(return_value=None),
                ),
                delivery=SimpleNamespace(
                    latest_publication=AsyncMock(return_value=None)
                ),
            ),
            registry=SimpleNamespace(state=AsyncMock(return_value=state)),
        ),
    )


async def test_managed_legacy_tool_requires_trusted_admission() -> None:
    capability = "life.memory_review"
    service = _service()
    with pytest.raises(PermissionError, match="RequiresCapabilityCall"):
        await require_optional_capability(service, capability)
    with bind_capability_execution(capability):
        await require_optional_capability(service, capability)
    assert current_capability_execution() == ""


async def test_pause_and_missing_runtime_fail_closed_even_with_admission() -> None:
    service = _service(enabled=False)
    with bind_capability_execution("life.memory_review"):
        with pytest.raises(PermissionError, match="NotEnabled"):
            await require_optional_capability(service, "life.memory_review")
        service._opportunity_runtime = None
        with pytest.raises(RuntimeError, match="NotReady"):
            await require_optional_capability(service, "life.memory_review")


async def test_wrong_capability_and_cancelled_context_do_not_leak() -> None:
    service = _service()
    with pytest.raises(asyncio.CancelledError):
        with bind_capability_execution("life.file_care"):
            with pytest.raises(PermissionError):
                await require_optional_capability(service, "life.memory_review")
            raise asyncio.CancelledError
    assert current_capability_execution() == ""


async def test_unmigrated_legacy_mode_does_not_need_registry() -> None:
    service = _service(managed=False)
    service._opportunity_runtime = None
    await require_optional_capability(service, "life.memory_review")


def test_durable_cutover_cannot_be_undone_by_old_config_default() -> None:
    service = LifeEngineService.__new__(LifeEngineService)
    service._cfg = lambda: SimpleNamespace(opportunity=SimpleNamespace(enabled=False))
    assert not service.opportunity_managed
    service._opportunity_cutover_marker = object()
    assert service.opportunity_managed


@pytest.mark.parametrize("selected", [False, True])
async def test_attach_borrows_exact_runtime_and_never_initializes_schema(
    selected: bool,
    monkeypatch,
) -> None:
    from plugins.life_engine.service import opportunity_runtime as module

    claim = object()
    storage = SimpleNamespace(acquire_singleton_writer=AsyncMock(return_value=claim))
    stores = SimpleNamespace(authority=object(), scheduler=object(), delivery=object())
    attach = AsyncMock(return_value=stores)
    monkeypatch.setattr(module, "open_opportunity_stores", attach)
    actor_check = AsyncMock(return_value=True)
    hold = object()
    service = SimpleNamespace(
        storage_runtime=storage if selected else None,
        _local_proactive_runtime=(
            None if selected else SimpleNamespace(runtime=storage, lease_seconds=30)
        ),
        _selectable_storage_enabled=selected,
        _storage_factory_settings=SimpleNamespace(authority_lease_seconds=30),
        _storage_writer_instance_id="instance:test",
        _validate_learning_decision_actor=actor_check,
        _proactive_actor_gate=SimpleNamespace(hold=hold),
        _opportunity_wake_event=asyncio.Event(),
        _get_life_event_store=lambda: SimpleNamespace(append=AsyncMock(), runtime=storage),
        runtime_state_store=lambda: SimpleNamespace(runtime=storage),
        _cfg=lambda: SimpleNamespace(
            opportunity=LifeEngineConfig.OpportunitySection(),
        ),
    )
    if not selected:
        with pytest.raises(RuntimeError, match="SelectedStorageRequired"):
            await module.attach_opportunity_runtime(service)
        attach.assert_not_awaited()
        storage.acquire_singleton_writer.assert_not_awaited()
        return
    runtime = await module.attach_opportunity_runtime(service)
    assert runtime.stores is stores
    assert attach.await_count == 2
    for call in attach.await_args_list:
        assert call.args == (storage,)
        assert call.kwargs["initialize_schema"] is False
    final = attach.await_args_list[-1].kwargs
    assert final["writer_claim"] is claim
    assert final["validate_active_actor"] is None
    assert final["actor_decision_guard"] is None
    # Discovery attaches no native executors and adopts no defaults.
    assert not service._opportunity_wake_event.is_set()


async def test_cutover_load_reads_the_already_open_runtime(monkeypatch) -> None:
    from plugins.life_engine.storage import opportunity_schema

    storage, marker = object(), object()
    read = AsyncMock(return_value=marker)
    monkeypatch.setattr(opportunity_schema, "read_opportunity_runtime_marker", read)
    service = LifeEngineService.__new__(LifeEngineService)
    service._storage_runtime = storage
    service._selectable_storage_enabled = True
    service._local_proactive_runtime = None
    await service._load_opportunity_runtime_mode()
    read.assert_awaited_once_with(storage)
    assert service._opportunity_cutover_marker is marker
    assert service.opportunity_managed


async def test_unmanaged_startup_does_not_attach_opportunity_runtime(
    monkeypatch,
) -> None:
    from plugins.life_engine.service import opportunity_runtime as module

    attach = AsyncMock(side_effect=AssertionError("must not attach"))
    monkeypatch.setattr(module, "attach_opportunity_runtime", attach)
    service = LifeEngineService.__new__(LifeEngineService)
    service._cfg = lambda: SimpleNamespace(opportunity=SimpleNamespace(enabled=False))
    service._opportunity_cutover_marker = None
    service._opportunity_runtime = None
    await service._initialize_opportunity_runtime()
    attach.assert_not_called()
    assert service._opportunity_runtime is None


async def test_enabled_switch_without_schema_fails_closed_and_names_prepare_script(
    monkeypatch,
) -> None:
    from plugins.life_engine.service import opportunity_runtime as module
    from plugins.life_engine.storage.opportunity_schema import OpportunitySchemaNotReady

    monkeypatch.setattr(
        module,
        "attach_opportunity_runtime",
        AsyncMock(
            side_effect=OpportunitySchemaNotReady(
                "OpportunitySchemaNotReady:missing_table:opportunity_provider_events"
            )
        ),
    )
    service = LifeEngineService.__new__(LifeEngineService)
    service._cfg = lambda: SimpleNamespace(opportunity=SimpleNamespace(enabled=True))
    service._opportunity_cutover_marker = None
    with pytest.raises(OpportunitySchemaNotReady, match="prepare_opportunity_runtime"):
        await service._initialize_opportunity_runtime()


@pytest.mark.parametrize("pending", [True, False])
async def test_startup_wakes_from_durable_heartbeat_inbox(monkeypatch, pending):
    from plugins.life_engine.service import opportunity_runtime as module

    runtime = SimpleNamespace(
        restore=AsyncMock(),
        health=AsyncMock(return_value={"status": "healthy"}),
    )
    monkeypatch.setattr(
        module, "attach_opportunity_runtime", AsyncMock(return_value=runtime)
    )
    service = LifeEngineService.__new__(LifeEngineService)
    service._opportunity_cutover_marker = object()
    service._opportunity_wake_event = asyncio.Event()
    inbox = SimpleNamespace(has_pending=AsyncMock(return_value=pending))
    service._heartbeat_inbox = lambda: inbox

    await service._initialize_opportunity_runtime()

    assert service._opportunity_wake_event.is_set() is pending
    runtime.restore.assert_awaited_once()
    inbox.has_pending.assert_awaited_once()


def test_delivery_retry_is_bounded_and_does_not_create_or_complete_work():
    service = LifeEngineService.__new__(LifeEngineService)
    service._opportunity_wake_event = asyncio.Event()
    service._opportunity_health = {"scheduler_owner": True}
    assert service._request_opportunity_delivery_retry(1) == 5.0
    assert service._request_opportunity_delivery_retry(2) == 10.0
    assert service._request_opportunity_delivery_retry(10000) == 60.0
    assert service._opportunity_wake_event.is_set()
    assert service._opportunity_health["scheduler_owner"]
    assert service._opportunity_health["delivery_retry_pending"]
    assert "completed" not in service._opportunity_health


async def test_managed_heartbeat_retry_counts_each_round_once():
    service = LifeEngineService.__new__(LifeEngineService)
    service._state = SimpleNamespace(running=True, self_pause_until="")
    service._cfg = lambda: SimpleNamespace(
        settings=SimpleNamespace(log_heartbeat=False)
    )
    service._effective_heartbeat_interval = lambda: 1
    service._opportunity_runtime = object()
    service._opportunity_health = {}
    service._opportunity_wake_event = asyncio.Event()
    service._opportunity_wake_event.set()
    service._stop_event = asyncio.Event()
    service._sleep_state_active = False
    service._self_pause_skip_logged = False
    service._in_sleep_window_now = lambda: (False, "")
    service._self_pause_status = lambda: (False, None, "", "")
    inbox = SimpleNamespace(has_pending=AsyncMock(return_value=True))
    service._heartbeat_inbox = lambda: inbox
    retries, delays = [], []

    def retry(failure_count):
        retries.append(failure_count)
        delays.append(
            LifeEngineService._request_opportunity_delivery_retry(
                service, failure_count
            )
        )
        return 0.0  # No real sleep in this isolated loop test.

    async def run_round(**_kwargs):
        if len(retries) == 2:
            service._state.running = False
        return "", SimpleNamespace(content="", committed=False)

    service._request_opportunity_delivery_retry = retry
    service._run_heartbeat_round = run_round
    await service._heartbeat_loop()
    assert retries == [1, 2, 3]
    assert delays == [5.0, 10.0, 20.0]


async def test_managed_mode_never_renders_legacy_invitation_page(monkeypatch) -> None:
    from plugins.life_engine.opportunity import bus as module

    collect = AsyncMock(side_effect=AssertionError("old semantic producers called"))
    monkeypatch.setattr(module, "collect_all_offers", collect)
    bus = module.OpportunityBus(SimpleNamespace(opportunity_managed=True))
    assert await bus.collect_and_render() is None
    collect.assert_not_awaited()


async def test_owned_task_cancellation_is_not_parent_cancellation(monkeypatch) -> None:
    from plugins.life_engine.service import core

    ready = asyncio.Event()

    async def child():
        ready.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(child())
    await ready.wait()
    monkeypatch.setattr(
        core,
        "get_task_manager",
        lambda: SimpleNamespace(get_task=lambda _: SimpleNamespace(task=task)),
    )
    service = LifeEngineService.__new__(LifeEngineService)
    task.cancel()
    await service._await_managed_task("owned", timeout=0.01, strict=True)
    assert task.cancelled()
    assert not asyncio.current_task().cancelling()


async def test_uncooperative_owned_task_reports_bounded_failure(monkeypatch) -> None:
    from plugins.life_engine.service import core

    ready, release = asyncio.Event(), asyncio.Event()

    async def stubborn():
        ready.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    task = asyncio.create_task(stubborn())
    await ready.wait()
    monkeypatch.setattr(
        core,
        "get_task_manager",
        lambda: SimpleNamespace(get_task=lambda _: SimpleNamespace(task=task)),
    )
    service = LifeEngineService.__new__(LifeEngineService)
    try:
        with pytest.raises(RuntimeError, match="ManagedTaskQuiescenceTimeout"):
            await service._await_managed_task("owned", timeout=0.01, strict=True)
        assert not task.done()
    finally:
        release.set()
        await task


async def test_caller_cancel_during_stop_propagates_without_cancelling_child(
    monkeypatch,
) -> None:
    from plugins.life_engine.service import core

    release = asyncio.Event()
    task = asyncio.create_task(release.wait())
    monkeypatch.setattr(
        core,
        "get_task_manager",
        lambda: SimpleNamespace(get_task=lambda _: SimpleNamespace(task=task)),
    )
    service = LifeEngineService.__new__(LifeEngineService)
    waiter = asyncio.create_task(
        service._await_managed_task("owned", timeout=10, strict=True)
    )
    await asyncio.sleep(0)
    waiter.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not task.cancelled()
    finally:
        release.set()
        await task
