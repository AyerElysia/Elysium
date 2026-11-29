"""Local contract for the subject-managed Opportunity authority."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from plugins.life_engine.opportunity.catalog import CapabilityCatalog
from plugins.life_engine.opportunity.native_dispatch import NativeCapabilityExecutor
from plugins.life_engine.opportunity.registry import CapabilityRuntimeRegistry
from plugins.life_engine.opportunity.runtime import OpportunityCaller, OpportunityRuntime
from plugins.life_engine.service.event_bus import LifeEvent
from plugins.life_engine.storage.authority import (
    FileAuthorityRegistry,
    StaleAuthorityToken,
)
from plugins.life_engine.storage.contracts import (
    StorageBackendRuntime,
    StorageRuntimeClosed,
)
from plugins.life_engine.storage.domain_factory import open_presence_world_stores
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
from plugins.life_engine.storage.opportunity_contracts import (
    OPPORTUNITY_SCHEDULER_CLAIM_NAMESPACE,
    OPPORTUNITY_SCHEDULER_CLAIM_STATE_KEY,
    OpportunityAction,
    OpportunityActorInactive,
    OpportunityConflict,
    OpportunityDeliveryReceipt,
    OpportunityDeliveryRejected,
    OpportunityHistoryFamily,
    OpportunityPublication,
    OpportunityRegistrationCommand,
    OpportunitySchedule,
    OpportunitySchedulerClaimRequired,
    OpportunityStatus,
    ProviderAction,
    ProviderBindingCommand,
    ProviderStatus,
    PublicationStatus,
    WorkflowVersion,
    WorkflowVersionCommand,
)
from plugins.life_engine.storage.opportunity_factory import open_opportunity_stores
from plugins.life_engine.storage.opportunity_schema import (
    OpportunitySchemaNotReady,
    mark_opportunity_runtime_managed,
    read_opportunity_runtime_marker,
)
from plugins.life_engine.storage.writer_claims import SingletonWriterClaimLost
from src.kernel.storage import canonical_json

_ACTOR = "consciousness:opportunity-contract:1"
_OCCURRED_AT = "2026-09-05T00:00:00+00:00"


def _sha(value: str | bytes) -> str:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(raw).hexdigest()


async def _append_publication_event(
    runtime: StorageBackendRuntime,
    publication,
    occurrence,
) -> str:
    store = await open_life_event_store(runtime, initialize_schema=True)
    payload = asdict(occurrence)
    payload["schema_version"] = 1
    payload["meaning"] = "availability_only"
    content = canonical_json(payload)
    await store.append(
        LifeEvent(
            event_id=publication.life_event_occurrence_id,
            sequence=0,
            occurrence_id=publication.life_event_occurrence_id,
            timestamp=occurrence.available_at,
            source="opportunity_runtime",
            channel="life",
            event_type="opportunity.available",
            content=content,
            source_instance_id="infrastructure:opportunity-scheduler",
            causation_id=occurrence.occurrence_id,
            metadata={"opportunity_occurrence_id": occurrence.occurrence_id},
        )
    )
    return _sha(content)


def _generation() -> BackendGeneration:
    return BackendGeneration(
        generation_id="opportunity-local-v1",
        backend=BackendKind.LOCAL,
        schema_version=1,
        source_snapshot_sha256="1" * 64,
        root_hashes={"opportunity": "2" * 64},
        frontiers={"opportunity": 0},
        created_at="2026-09-05T00:00:00+00:00",
        verified_at="2026-09-05T00:01:00+00:00",
        status=GenerationStatus.VERIFIED,
    )


@asynccontextmanager
async def _local_runtime(tmp_path: Path) -> AsyncIterator[StorageBackendRuntime]:
    authority_path = tmp_path / "authority.json"
    registry = FileAuthorityRegistry(authority_path)
    generation = _generation()
    await registry.register_generation(generation)
    token = await registry.activate_generation(
        generation.generation_id,
        expected_epoch=0,
        owner_id="opportunity-contract",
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
            fencing_token_env="TEST_OPPORTUNITY_FENCE",
            local=LocalBackendSettings(
                database_path=tmp_path / "life.sqlite3",
                authority_state_path=authority_path,
            ),
        ),
        environment={"TEST_OPPORTUNITY_FENCE": token.fencing_token},
    )
    try:
        yield runtime
    finally:
        await runtime.close()
        try:
            await registry.revoke(token)
        except StaleAuthorityToken:
            pass


async def _register_actor(runtime: StorageBackendRuntime) -> None:
    stores = await open_presence_world_stores(runtime, initialize_schema=True)
    await stores.presence.commit(
        {
            "instance_id": _ACTOR,
            "kind": "opportunity-contract",
            "display_name": "Opportunity contract actor",
            "status": "active",
            "created_at": _OCCURRED_AT,
            "last_active_at": _OCCURRED_AT,
            "suspended_at": "",
            "stream_ids": ["stream:opportunity-contract"],
            "perception_filter": {},
            "metadata": {},
            "session_id": "session:opportunity-contract",
            "process_epoch": "process:opportunity-contract",
            "lease_expires_at": "",
            "lease_duration_seconds": None,
            "revision": 0,
        },
        expected_revision=None,
        event_type="consciousness.instance_registered",
        event_payload={"occurred_at": _OCCURRED_AT},
    )


async def _open_ready(runtime: StorageBackendRuntime):
    unclaimed = await open_opportunity_stores(runtime, initialize_schema=True)
    claim = await runtime.acquire_singleton_writer(
        namespace=OPPORTUNITY_SCHEDULER_CLAIM_NAMESPACE,
        state_key=OPPORTUNITY_SCHEDULER_CLAIM_STATE_KEY,
        owner_instance_id="opportunity-scheduler:contract",
        lease_seconds=120,
    )
    claimed = await open_opportunity_stores(runtime, writer_claim=claim)
    assert claimed.scheduler is not None
    return unclaimed, claimed, claim


def _workflow_command(
    provider_id: str,
    identity: str,
    *,
    expected_revision: int = 0,
    actor: str = _ACTOR,
    content: str | None = None,
    reason: str = "我明确采用这个流程版本。",
) -> WorkflowVersionCommand:
    raw = (
        content or f"version: {expected_revision + 1}\nprovider: {provider_id}\n🌸"
    ).encode("utf-8")
    return WorkflowVersionCommand(
        occurrence_id=f"opportunity:workflow-decision:{identity}",
        workflow_id=f"workflow:{provider_id}",
        provider_id=provider_id,
        actor_consciousness_instance_id=actor,
        source_instance_id=actor,
        source_occurrence_ids=(f"life:event:{identity}",),
        causation_occurrence_id=f"life:cause:{identity}",
        expected_revision=expected_revision,
        schema_version=1,
        content_bytes=raw,
        content_sha256=_sha(raw),
        reason=reason,
        occurred_at=_OCCURRED_AT,
    )


def _provider_command(
    provider_id: str,
    workflow: WorkflowVersion,
    identity: str,
    *,
    action: ProviderAction = ProviderAction.INSTALL,
    expected_revision: int = 0,
    actor: str = _ACTOR,
) -> ProviderBindingCommand:
    return ProviderBindingCommand(
        occurrence_id=f"opportunity:provider-decision:{identity}",
        provider_id=provider_id,
        action=action,
        actor_consciousness_instance_id=actor,
        source_instance_id=actor,
        source_occurrence_ids=(f"life:event:{identity}",),
        causation_occurrence_id=f"life:cause:{identity}",
        expected_revision=expected_revision,
        descriptor_version="1",
        descriptor_sha256=_sha(f"descriptor:{provider_id}:1"),
        workflow_id=workflow.workflow_id,
        workflow_revision=workflow.revision,
        workflow_sha256=workflow.content_sha256,
        reason=f"我明确执行 provider {action.value}。",
        occurred_at=_OCCURRED_AT,
    )


def _registration_command(
    opportunity_id: str,
    provider_id: str,
    workflow: WorkflowVersion,
    identity: str,
    *,
    action: OpportunityAction = OpportunityAction.OPEN,
    expected_revision: int = 0,
    schedule: OpportunitySchedule = OpportunitySchedule.MANUAL,
    first_due_at: str = "",
    interval_seconds: int = 0,
    referent_id: str = "learning:reflection",
    referent_revision: int = 1,
    reason: str = "我明确打开这次机会。",
) -> OpportunityRegistrationCommand:
    return OpportunityRegistrationCommand(
        occurrence_id=f"opportunity:registration-decision:{identity}",
        opportunity_id=opportunity_id,
        provider_id=provider_id,
        action=action,
        actor_consciousness_instance_id=_ACTOR,
        source_instance_id=_ACTOR,
        source_occurrence_ids=(f"life:event:{identity}",),
        causation_occurrence_id=f"life:cause:{identity}",
        expected_revision=expected_revision,
        referent_kind="skill",
        referent_id=referent_id,
        referent_revision=referent_revision,
        referent_sha256=_sha(f"{referent_id}:{referent_revision}"),
        workflow_id=workflow.workflow_id,
        workflow_revision=workflow.revision,
        workflow_sha256=workflow.content_sha256,
        schedule=schedule,
        first_due_at=first_due_at,
        interval_seconds=interval_seconds,
        reason=reason,
        occurred_at=_OCCURRED_AT,
    )


async def _install_provider(authority, provider_id: str) -> WorkflowVersion:
    workflow = await authority.append_workflow(
        _workflow_command(provider_id, f"{provider_id}:workflow")
    )
    await authority.manage_provider(
        _provider_command(provider_id, workflow, f"{provider_id}:install")
    )
    return workflow


async def test_local_readiness_requires_exact_immutability_trigger_contract(
    tmp_path: Path,
) -> None:
    trigger_name = "opportunity_workflow_versions_immutable_update_v1"
    async with _local_runtime(tmp_path) as runtime:
        await open_opportunity_stores(runtime, initialize_schema=True)

        async with runtime.unit_of_work() as uow:
            await uow.session.execute(text(f"DROP TRIGGER {trigger_name}"))
        with pytest.raises(
            OpportunitySchemaNotReady,
            match=f"missing_trigger:{trigger_name}",
        ):
            await open_opportunity_stores(runtime)
        await open_opportunity_stores(runtime, initialize_schema=True)

        async with runtime.unit_of_work() as uow:
            await uow.session.execute(text(f"DROP TRIGGER {trigger_name}"))
            await uow.session.execute(
                text(
                    f"""CREATE TRIGGER {trigger_name}
                    BEFORE UPDATE ON opportunity_provider_events BEGIN
                        SELECT RAISE(ABORT, 'OpportunityImmutable');
                    END"""
                )
            )
        with pytest.raises(
            OpportunitySchemaNotReady,
            match=f"trigger_table_mismatch:{trigger_name}",
        ):
            await open_opportunity_stores(runtime)

        async with runtime.unit_of_work() as uow:
            await uow.session.execute(text(f"DROP TRIGGER {trigger_name}"))
            await uow.session.execute(
                text(
                    f"""CREATE TRIGGER {trigger_name}
                    BEFORE UPDATE ON opportunity_workflow_versions BEGIN
                        SELECT RAISE(ABORT, 'WrongImmutabilityPolicy');
                    END"""
                )
            )
        with pytest.raises(
            OpportunitySchemaNotReady,
            match=f"trigger_definition_mismatch:{trigger_name}",
        ):
            await open_opportunity_stores(runtime)

        async with runtime.unit_of_work() as uow:
            await uow.session.execute(text(f"DROP TRIGGER {trigger_name}"))
        await open_opportunity_stores(runtime, initialize_schema=True)
        reopened = await open_opportunity_stores(runtime)
        assert reopened.authority is not None


async def test_schema_is_explicit_and_authority_is_actor_gated_and_immutable(
    tmp_path: Path,
) -> None:
    async with _local_runtime(tmp_path) as runtime:
        with pytest.raises(OpportunitySchemaNotReady):
            await open_opportunity_stores(runtime)
        assert await read_opportunity_runtime_marker(runtime) is None

        unclaimed, claimed, _ = await _open_ready(runtime)
        assert await read_opportunity_runtime_marker(runtime) is None
        assert unclaimed.scheduler is None
        assert claimed.scheduler is not None
        with pytest.raises(OpportunitySchedulerClaimRequired):
            await unclaimed.authority.materialize_due()  # type: ignore[attr-defined]

        await open_presence_world_stores(runtime, initialize_schema=True)
        missing_actor = _workflow_command(
            "provider:actor-gate",
            "missing-actor",
            actor="consciousness:missing",
        )
        with pytest.raises(OpportunityActorInactive):
            await unclaimed.authority.append_workflow(missing_actor)

        await _register_actor(runtime)
        workflow_command = _workflow_command(
            "provider:learning",
            "learning-v1",
            content="步骤一：观察。\n步骤二：反思。🌸",
        )
        workflow = await unclaimed.authority.append_workflow(workflow_command)
        replay = await unclaimed.authority.append_workflow(workflow_command)
        assert replay == replace(workflow, idempotent_replay=True)
        changed = "同一个 occurrence 不能换内容".encode()
        with pytest.raises(OpportunityConflict):
            await unclaimed.authority.append_workflow(
                replace(
                    workflow_command,
                    content_bytes=changed,
                    content_sha256=_sha(changed),
                )
            )

        install_command = _provider_command(
            "provider:learning",
            workflow,
            "learning-install",
        )
        installed = await unclaimed.authority.manage_provider(install_command)
        assert installed.status == ProviderStatus.ENABLED
        assert await unclaimed.authority.manage_provider(install_command) == replace(
            installed,
            idempotent_replay=True,
        )
        with pytest.raises(OpportunityConflict) as conflict:
            await unclaimed.authority.manage_provider(
                _provider_command(
                    "provider:learning",
                    workflow,
                    "learning-stale",
                    action=ProviderAction.PAUSE,
                    expected_revision=9,
                )
            )
        assert conflict.value.actual_revision == 1

        registration_command = _registration_command(
            "opportunity:learning",
            "provider:learning",
            workflow,
            "learning-open",
        )
        opened = await unclaimed.authority.decide_opportunity(registration_command)
        assert opened.status == OpportunityStatus.OPEN
        assert await unclaimed.authority.decide_opportunity(
            registration_command
        ) == replace(opened, idempotent_replay=True)

        with pytest.raises(DBAPIError, match="OpportunityImmutable"):
            async with runtime.unit_of_work() as uow:
                await uow.session.execute(
                    text(
                        """UPDATE opportunity_workflow_versions
                        SET reason='tampered' WHERE occurrence_id=:occurrence_id"""
                    ),
                    {"occurrence_id": workflow.occurrence_id},
                )

        health = await unclaimed.authority.health_snapshot()
        assert health["status"] == "healthy"
        assert health["workflow_version_count"] == 1
        assert "步骤一" not in str(health)
        assert "reason" not in str(health).lower()

        marker = await mark_opportunity_runtime_managed(
            runtime,
            migration_occurrence_id="opportunity:migration:contract-v1",
        )
        assert marker.schema_version == 2
        assert await read_opportunity_runtime_marker(runtime) == marker
        assert (
            await mark_opportunity_runtime_managed(
                runtime,
                migration_occurrence_id=marker.migration_occurrence_id,
            )
            == marker
        )
        with pytest.raises(OpportunityConflict, match="runtime_marker"):
            await mark_opportunity_runtime_managed(
                runtime,
                migration_occurrence_id="opportunity:migration:different",
            )
        with pytest.raises(DBAPIError, match="OpportunityImmutable"):
            async with runtime.unit_of_work() as uow:
                await uow.session.execute(
                    text(
                        """UPDATE opportunity_runtime_meta
                        SET schema_version=99 WHERE marker_key=:marker_key"""
                    ),
                    {"marker_key": marker.marker_key},
                )


async def test_provider_opportunity_and_history_pages_are_stable_and_complete(
    tmp_path: Path,
) -> None:
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        unclaimed, _, _ = await _open_ready(runtime)
        authority = unclaimed.authority

        workflows: dict[str, WorkflowVersion] = {}
        for index in range(3):
            provider_id = f"provider:{index}"
            workflows[provider_id] = await _install_provider(authority, provider_id)

        provider_first = await authority.page_providers(limit=2)
        assert [item.provider_id for item in provider_first.items] == [
            "provider:0",
            "provider:1",
        ]
        assert provider_first.continuation
        await _install_provider(authority, "provider:3")
        provider_second = await authority.page_providers(
            limit=2,
            continuation=provider_first.continuation,
        )
        assert [item.provider_id for item in provider_second.items] == ["provider:2"]
        assert provider_second.source_frontier == provider_first.source_frontier
        assert not provider_second.continuation
        assert len((await authority.page_providers(limit=10)).items) == 4

        workflow = workflows["provider:0"]
        for index in range(3):
            await authority.decide_opportunity(
                _registration_command(
                    f"opportunity:{index}",
                    "provider:0",
                    workflow,
                    f"opportunity-{index}",
                )
            )
        opportunity_first = await authority.page_opportunities(limit=2)
        await authority.decide_opportunity(
            _registration_command(
                "opportunity:3",
                "provider:0",
                workflow,
                "opportunity-3",
            )
        )
        opportunity_second = await authority.page_opportunities(
            limit=2,
            continuation=opportunity_first.continuation,
        )
        assert [item.opportunity_id for item in opportunity_first.items] == [
            "opportunity:0",
            "opportunity:1",
        ]
        assert [item.opportunity_id for item in opportunity_second.items] == [
            "opportunity:2"
        ]
        assert opportunity_second.source_frontier == opportunity_first.source_frontier

        await authority.manage_provider(
            _provider_command(
                "provider:0",
                workflow,
                "provider-0-pause",
                action=ProviderAction.PAUSE,
                expected_revision=1,
            )
        )
        resume_reason = "她自己决定恢复这个 provider；这是历史理由🌸。"
        resume = _provider_command(
            "provider:0",
            workflow,
            "provider-0-resume",
            action=ProviderAction.RESUME,
            expected_revision=2,
        )
        resume = replace(resume, reason=resume_reason)
        await authority.manage_provider(resume)

        history_ids: list[str] = []
        continuation = ""
        while True:
            page = await authority.page_history(
                OpportunityHistoryFamily.PROVIDER,
                aggregate_id="provider:0",
                limit=1,
                continuation=continuation,
            )
            history_ids.extend(item.occurrence_id for item in page.items)
            continuation = page.continuation
            if not continuation:
                break
        assert history_ids == [
            "opportunity:provider-decision:provider:0:install",
            "opportunity:provider-decision:provider-0-pause",
            "opportunity:provider-decision:provider-0-resume",
        ]
        chunk = await authority.read_history_reason_chunk(
            OpportunityHistoryFamily.PROVIDER,
            resume.occurrence_id,
            offset_bytes=0,
            max_bytes=19,
        )
        assert resume_reason.startswith(chunk.content)
        assert chunk.total_bytes == len(resume_reason.encode())
        with pytest.raises(ValueError, match="splits a UTF-8"):
            await authority.read_history_reason_chunk(
                OpportunityHistoryFamily.PROVIDER,
                resume.occurrence_id,
                offset_bytes=1,
                max_bytes=20,
            )

        workflow_chunk = await authority.read_workflow_chunk(
            workflow.workflow_id,
            workflow.revision,
            offset_bytes=0,
            max_bytes=13,
        )
        assert workflow.content_bytes.decode().startswith(workflow_chunk.content)
        assert workflow_chunk.total_bytes == len(workflow.content_bytes)


async def test_subject_can_bind_an_explicit_empty_workflow_version(
    tmp_path: Path,
) -> None:
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        unclaimed, _, _ = await _open_ready(runtime)
        authority = unclaimed.authority
        first = await _install_provider(authority, "provider:empty-workflow")
        empty = b""
        empty_version = await authority.append_workflow(
            replace(
                _workflow_command(
                    "provider:empty-workflow",
                    "explicit-empty",
                    expected_revision=first.revision,
                ),
                content_bytes=empty,
                content_sha256=_sha(empty),
            )
        )
        assert empty_version.revision == first.revision + 1
        assert empty_version.content_bytes == b""
        assert empty_version.content_sha256 == _sha(b"")

        await authority.manage_provider(
            _provider_command(
                "provider:empty-workflow",
                empty_version,
                "bind-explicit-empty",
                action=ProviderAction.BIND_WORKFLOW,
                expected_revision=1,
            )
        )
        binding = await authority.get_provider("provider:empty-workflow")
        assert binding is not None
        assert binding.workflow_revision == empty_version.revision
        assert binding.workflow_sha256 == _sha(b"")
        chunk = await authority.read_workflow_chunk(
            empty_version.workflow_id,
            empty_version.revision,
            offset_bytes=0,
            max_bytes=1,
        )
        assert chunk.content == ""
        assert chunk.total_bytes == 0
        assert chunk.next_offset_bytes == 0
        assert chunk.complete is True
        assert chunk.content_sha256 == _sha(b"")


async def test_explicit_uninstall_can_retire_a_superseded_package(
    tmp_path: Path,
) -> None:
    async with _local_runtime(tmp_path) as storage:
        await _register_actor(storage)
        stores = await open_opportunity_stores(storage, initialize_schema=True)
        authority = stores.authority
        provider_id = "life.file_care"
        workflow = await _install_provider(authority, provider_id)
        installed = await authority.get_provider(provider_id)
        assert installed is not None

        catalog = CapabilityCatalog()
        descriptor = catalog.discover_package(
            Path(__file__).resolve().parents[3]
            / "plugins/life_engine/opportunity/capabilities/file_care"
        )
        assert descriptor.package_sha256 != installed.descriptor_sha256

        async def check_actor(actor: str) -> None:
            assert actor == _ACTOR

        async def reject_unexpected_effect(*_args):
            pytest.fail("provider management must not execute or publish")

        registry = CapabilityRuntimeRegistry(
            catalog,
            dispatch=reject_unexpected_effect,
            factories={provider_id: NativeCapabilityExecutor},
        )
        runtime = OpportunityRuntime(
            stores,
            catalog,
            registry,
            check_actor=check_actor,
            publish_event=reject_unexpected_effect,
            wake=lambda: None,
        )
        caller = OpportunityCaller(
            actor_consciousness_instance_id=_ACTOR,
            source_instance_id=_ACTOR,
            source_occurrence_id="life:event:package-replaced",
            decision_occurrence_id="opportunity:provider-decision:uninstall-old-package",
            occurred_at=_OCCURRED_AT,
        )
        await runtime.restore()
        assert await authority.get_provider(provider_id) == installed
        assert not (await registry.state(provider_id)).enabled
        with pytest.raises(RuntimeError, match="OpportunityCapabilityPackageChanged"):
            await runtime.call(provider_id, "nucleus_list_files", {}, caller)

        removal = await runtime.manage(
            "capability.uninstall", provider_id, installed.revision, {}, "", caller,
        )
        assert removal["runtime_applied"] is True
        removed = await authority.get_provider(provider_id)
        assert removed is not None
        assert removed.status == ProviderStatus.UNINSTALLED
        assert removed.descriptor_version == installed.descriptor_version
        assert removed.descriptor_sha256 == installed.descriptor_sha256
        replay = await runtime.manage(
            "capability.uninstall", provider_id, installed.revision, {}, "", caller,
        )
        assert replay["provider"]["idempotent_replay"] is True

        installed_again = await runtime.manage(
            "capability.reinstall",
            provider_id,
            removed.revision,
            {
                "workflow_id": workflow.workflow_id,
                "workflow_revision": workflow.revision,
                "workflow_sha256": workflow.content_sha256,
            },
            "",
            replace(caller, decision_occurrence_id="opportunity:provider-decision:reinstall"),
        )
        assert installed_again["runtime_applied"] is True
        current = await authority.get_provider(provider_id)
        assert current is not None
        assert current.descriptor_sha256 == descriptor.package_sha256
        assert current.revision == installed.revision + 2
        assert (await registry.state(provider_id)).enabled


async def test_runtime_ignores_retired_provider_before_scheduler_limits(
    tmp_path: Path,
) -> None:
    async with _local_runtime(tmp_path) as storage:
        await _register_actor(storage)
        unclaimed, claimed, _claim = await _open_ready(storage)
        authority = unclaimed.authority
        scheduler = claimed.scheduler
        assert scheduler is not None
        retired_id = "life.learning"
        current_id = "life.memory_review"
        retired_workflow = await _install_provider(authority, retired_id)
        current_workflow = await _install_provider(authority, current_id)
        first_due = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()

        for opportunity_id in (
            "opportunity:a-retired-awaiting",
            "opportunity:b-retired-pending",
        ):
            await authority.decide_opportunity(
                _registration_command(
                    opportunity_id,
                    retired_id,
                    retired_workflow,
                    opportunity_id,
                    schedule=OpportunitySchedule.AT,
                    first_due_at=first_due,
                )
            )
        retired_occurrences = await scheduler.materialize_due()
        retired_publications = await scheduler.pending_publications()
        assert len(retired_publications) == 2
        already_sent, pending = retired_publications
        already_sent_occurrence = next(
            item
            for item in retired_occurrences
            if item.occurrence_id == already_sent.occurrence_id
        )
        published_before_upgrade = await scheduler.mark_published(
            already_sent.outbox_id,
            expected_revision=already_sent.revision,
            life_event_sha256=await _append_publication_event(
                storage, already_sent, already_sent_occurrence
            ),
        )

        retired_due_id = "opportunity:c-retired-due"
        current_due_id = "opportunity:z-current"
        for opportunity_id, provider_id, workflow in (
            (retired_due_id, retired_id, retired_workflow),
            (current_due_id, current_id, current_workflow),
        ):
            await authority.decide_opportunity(
                _registration_command(
                    opportunity_id,
                    provider_id,
                    workflow,
                    opportunity_id,
                    schedule=OpportunitySchedule.AT,
                    first_due_at=first_due,
                )
            )

        catalog = CapabilityCatalog()
        catalog.discover_package(
            Path(__file__).resolve().parents[3]
            / "plugins/life_engine/opportunity/capabilities/memory_review"
        )
        life_events = await open_life_event_store(storage)
        sent: list[LifeEvent] = []
        wakes: list[None] = []

        async def reject_unexpected_execution(*_args):
            pytest.fail("the scheduler must not execute an operation")

        async def publish(event: LifeEvent) -> LifeEvent:
            sent.append(event)
            return await life_events.append(event)

        runtime = OpportunityRuntime(
            claimed,
            catalog,
            CapabilityRuntimeRegistry(catalog, dispatch=reject_unexpected_execution),
            check_actor=reject_unexpected_execution,
            publish_event=publish,
            wake=lambda: wakes.append(None),
        )
        assert await runtime.pump(limit=1) == 1
        assert [event.metadata["capability_id"] for event in sent] == [current_id]
        assert wakes == [None]
        assert await scheduler.list_occurrences(retired_due_id) == ()
        assert await scheduler.pending_publications(limit=1) == (pending,)
        assert await unclaimed.delivery.awaiting_delivery(limit=1) == (
            published_before_upgrade,
        )
        awaiting = await unclaimed.delivery.awaiting_delivery(
            limit=1, provider_ids=(current_id,)
        )
        assert [item.opportunity_id for item in awaiting] == [current_due_id]
        assert (
            await authority.get_provider(retired_id)
        ).status == ProviderStatus.ENABLED
        assert (
            await authority.get_opportunity(retired_due_id)
        ).status == OpportunityStatus.OPEN


async def test_due_publication_exact_delivery_and_restart_reconcile_are_separate(
    tmp_path: Path,
) -> None:
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        unclaimed, claimed, claim = await _open_ready(runtime)
        authority = unclaimed.authority
        scheduler = claimed.scheduler
        assert scheduler is not None
        workflow = await _install_provider(authority, "provider:heartbeat")
        first_due = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
        await authority.decide_opportunity(
            _registration_command(
                "opportunity:heartbeat",
                "provider:heartbeat",
                workflow,
                "heartbeat-open",
                schedule=OpportunitySchedule.INTERVAL,
                first_due_at=first_due,
                interval_seconds=3600,
                referent_id="heartbeat:active",
                referent_revision=7,
            )
        )

        materialized = await scheduler.materialize_due()
        assert len(materialized) == 1
        occurrence = materialized[0]
        assert occurrence.referent_id == "heartbeat:active"
        assert occurrence.referent_revision == 7
        assert occurrence.referent_sha256 == _sha("heartbeat:active:7")
        assert await scheduler.get_occurrence(occurrence.occurrence_id) == occurrence
        assert await scheduler.materialize_due() == ()

        publication = (await scheduler.pending_publications())[0]
        event_digest = await _append_publication_event(
            runtime,
            publication,
            occurrence,
        )
        published = await scheduler.mark_published(
            publication.outbox_id,
            expected_revision=publication.revision,
            life_event_sha256=event_digest,
        )
        assert published.status == PublicationStatus.PUBLISHED
        assert (
            await unclaimed.delivery.get_publication(published.life_event_occurrence_id)
            == published
        )
        assert await unclaimed.delivery.awaiting_delivery() == (published,)

        reopened = await open_opportunity_stores(runtime, writer_claim=claim)
        assert reopened.scheduler is not None
        assert await reopened.delivery.awaiting_delivery() == (published,)
        assert await reopened.scheduler.materialize_due() == ()

        context = b"<opportunity_available id='heartbeat'/>"
        context_sha = _sha(context)
        invalid = OpportunityDeliveryReceipt(
            receipt_id="opportunity:receipt:invalid",
            occurrence_id=occurrence.occurrence_id,
            life_event_occurrence_id=published.life_event_occurrence_id,
            consumer_consciousness_instance_id="consciousness:heartbeat:1",
            context_delivery_id="context:heartbeat:1",
            final_request_id="request:heartbeat:1",
            final_attempt_id="attempt:heartbeat:1",
            exact_present=True,
            expected_bytes=len(context),
            effective_bytes=len(context) - 1,
            expected_sha256=context_sha,
            effective_sha256=_sha(context[:-1]),
            perceived_at=datetime.now(UTC).isoformat(),
        )
        with pytest.raises(OpportunityDeliveryRejected):
            await unclaimed.delivery.commit_exact(invalid)

        receipt = replace(
            invalid,
            receipt_id="opportunity:receipt:exact",
            effective_bytes=len(context),
            effective_sha256=context_sha,
        )
        committed = await unclaimed.delivery.commit_exact(receipt)
        replay = await unclaimed.delivery.commit_exact(receipt)
        assert replay.record == replace(committed.record, idempotent_replay=True)
        second_attempt = replace(
            receipt,
            receipt_id="opportunity:receipt:exact:attempt-2",
            final_request_id="request:heartbeat:2",
            final_attempt_id="attempt:heartbeat:2",
        )
        second_consumer = replace(
            receipt,
            receipt_id="opportunity:receipt:exact:consumer-2",
            consumer_consciousness_instance_id="consciousness:heartbeat:2",
            final_request_id="request:heartbeat:consumer-2",
            final_attempt_id="attempt:heartbeat:consumer-2",
        )
        await unclaimed.delivery.commit_exact(second_attempt)
        await unclaimed.delivery.commit_exact(second_consumer)
        with pytest.raises(OpportunityConflict, match="delivery_receipt"):
            await unclaimed.delivery.commit_exact(
                replace(receipt, final_attempt_id="attempt:heartbeat:conflict")
            )
        deliveries = await unclaimed.delivery.list_deliveries("opportunity:heartbeat")
        assert {item.receipt.receipt_id for item in deliveries} == {
            receipt.receipt_id,
            second_attempt.receipt_id,
            second_consumer.receipt_id,
        }
        assert await reopened.delivery.awaiting_delivery() == ()

        # Receipt recording is an immutable fact.  Only the scheduler claim is
        # allowed to project it into next_due / activation state.
        before = await reopened.scheduler.scheduler_health_snapshot()
        assert before["pending_delivery_count"] == 1
        assert await reopened.scheduler.reconcile_deliveries() == (
            occurrence.occurrence_id,
        )
        assert await reopened.scheduler.reconcile_deliveries() == ()
        after = await reopened.scheduler.scheduler_health_snapshot()
        assert after["pending_delivery_count"] == 0
        assert await reopened.scheduler.materialize_due() == ()


async def test_pause_blocks_stale_publish_and_resume_reuses_only_published_history(
    tmp_path: Path,
) -> None:
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        unclaimed, claimed, _ = await _open_ready(runtime)
        authority = unclaimed.authority
        scheduler = claimed.scheduler
        assert scheduler is not None
        workflow = await _install_provider(authority, "provider:pause")
        due = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
        for suffix in ("published", "unpublished"):
            await authority.decide_opportunity(
                _registration_command(
                    f"opportunity:{suffix}",
                    "provider:pause",
                    workflow,
                    f"{suffix}-open",
                    schedule=OpportunitySchedule.AT,
                    first_due_at=due,
                    referent_id=f"referent:{suffix}:old",
                    referent_revision=4,
                )
            )
        occurrences = {
            item.opportunity_id: item for item in await scheduler.materialize_due()
        }
        published_occurrence = occurrences["opportunity:published"]
        unpublished_occurrence = occurrences["opportunity:unpublished"]
        publications = {
            item.opportunity_id: item for item in await scheduler.pending_publications()
        }
        published_digest = await _append_publication_event(
            runtime,
            publications["opportunity:published"],
            published_occurrence,
        )
        published = await scheduler.mark_published(
            publications["opportunity:published"].outbox_id,
            expected_revision=1,
            life_event_sha256=published_digest,
        )

        await authority.manage_provider(
            _provider_command(
                "provider:pause",
                workflow,
                "pause-provider",
                action=ProviderAction.PAUSE,
                expected_revision=1,
            )
        )
        assert await scheduler.pending_publications() == ()
        assert await unclaimed.delivery.awaiting_delivery() == ()
        with pytest.raises(OpportunityConflict, match="publication_evidence_missing"):
            await scheduler.mark_published(
                publications["opportunity:unpublished"].outbox_id,
                expected_revision=1,
                life_event_sha256=_sha("must-not-publish"),
            )
        cancelled = await unclaimed.delivery.get_publication(
            publications["opportunity:unpublished"].life_event_occurrence_id
        )
        assert cancelled is not None
        assert cancelled.status == PublicationStatus.CANCELLED

        await authority.manage_provider(
            _provider_command(
                "provider:pause",
                workflow,
                "resume-provider",
                action=ProviderAction.RESUME,
                expected_revision=2,
            )
        )
        # A published historical occurrence is woken again, not re-created.
        assert await unclaimed.delivery.awaiting_delivery() == (published,)
        assert (await scheduler.get_occurrence(published_occurrence.occurrence_id)) == (
            published_occurrence
        )
        replacements = await scheduler.materialize_due()
        assert len(replacements) == 1
        replacement = replacements[0]
        assert replacement.opportunity_id == "opportunity:unpublished"
        assert replacement.occurrence_id != unpublished_occurrence.occurrence_id
        assert replacement.due_index == unpublished_occurrence.due_index + 1
        assert replacement.referent_id == unpublished_occurrence.referent_id
        assert len(await scheduler.list_occurrences("opportunity:unpublished")) == 2


async def test_pause_after_life_event_append_preserves_publication_fact(
    tmp_path: Path,
) -> None:
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        unclaimed, claimed, _ = await _open_ready(runtime)
        authority = unclaimed.authority
        scheduler = claimed.scheduler
        assert scheduler is not None
        workflow = await _install_provider(authority, "provider:publish-race")
        await authority.decide_opportunity(
            _registration_command(
                "opportunity:publish-race",
                "provider:publish-race",
                workflow,
                "publish-race-open",
                schedule=OpportunitySchedule.AT,
                first_due_at=(datetime.now(UTC) - timedelta(seconds=2)).isoformat(),
            )
        )
        occurrence = (await scheduler.materialize_due())[0]
        publication = (await scheduler.pending_publications())[0]
        event_digest = await _append_publication_event(
            runtime,
            publication,
            occurrence,
        )

        await authority.manage_provider(
            _provider_command(
                "provider:publish-race",
                workflow,
                "publish-race-pause",
                action=ProviderAction.PAUSE,
                expected_revision=1,
            )
        )
        recovered = await scheduler.mark_published(
            publication.outbox_id,
            expected_revision=publication.revision,
            life_event_sha256=event_digest,
        )
        assert recovered.status == PublicationStatus.PUBLISHED
        assert recovered.revision == publication.revision + 2
        assert (
            await unclaimed.delivery.latest_publication("opportunity:publish-race")
            == recovered
        )
        assert (
            await unclaimed.delivery.latest_publication("opportunity:missing") is None
        )
        assert await unclaimed.delivery.awaiting_delivery() == ()

        context = b"<opportunity_available id='publish-race'/>"
        digest = _sha(context)
        commit = await unclaimed.delivery.commit_exact(
            OpportunityDeliveryReceipt(
                receipt_id="opportunity:receipt:publish-race",
                occurrence_id=occurrence.occurrence_id,
                life_event_occurrence_id=recovered.life_event_occurrence_id,
                consumer_consciousness_instance_id="consciousness:heartbeat:race",
                context_delivery_id="context:publish-race",
                final_request_id="request:publish-race",
                final_attempt_id="attempt:publish-race",
                exact_present=True,
                expected_bytes=len(context),
                effective_bytes=len(context),
                expected_sha256=digest,
                effective_sha256=digest,
                perceived_at=datetime.now(UTC).isoformat(),
            )
        )
        assert commit.record.receipt.occurrence_id == occurrence.occurrence_id
        assert await scheduler.reconcile_deliveries() == (occurrence.occurrence_id,)

        await authority.manage_provider(
            _provider_command(
                "provider:publish-race",
                workflow,
                "publish-race-resume",
                action=ProviderAction.RESUME,
                expected_revision=2,
            )
        )
        assert await unclaimed.delivery.awaiting_delivery() == ()
        assert await scheduler.materialize_due() == ()
        assert await scheduler.list_occurrences("opportunity:publish-race") == (
            occurrence,
        )


async def test_restart_recovers_cancelled_outbox_from_exact_life_event(
    tmp_path: Path,
) -> None:
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        unclaimed, claimed, claim = await _open_ready(runtime)
        authority = unclaimed.authority
        scheduler = claimed.scheduler
        assert scheduler is not None
        workflow = await _install_provider(authority, "provider:crash-window")
        await authority.decide_opportunity(
            _registration_command(
                "opportunity:crash-window",
                "provider:crash-window",
                workflow,
                "crash-window-open",
                schedule=OpportunitySchedule.AT,
                first_due_at=(datetime.now(UTC) - timedelta(seconds=2)).isoformat(),
            )
        )
        occurrence = (await scheduler.materialize_due())[0]
        publication = (await scheduler.pending_publications())[0]
        event_digest = await _append_publication_event(
            runtime,
            publication,
            occurrence,
        )

        # The event append committed, but the process lost its connection before
        # mark_published. A concurrent subject pause then cancelled the stale
        # projection. Restart reconciliation must recover the immutable fact
        # without appending a second event or waking the paused provider.
        await authority.manage_provider(
            _provider_command(
                "provider:crash-window",
                workflow,
                "crash-window-pause",
                action=ProviderAction.PAUSE,
                expected_revision=1,
            )
        )
        assert await scheduler.materialize_due() == ()
        cancelled = await unclaimed.delivery.get_publication(
            publication.life_event_occurrence_id
        )
        assert cancelled is not None
        assert cancelled.status == PublicationStatus.CANCELLED

        reopened = await open_opportunity_stores(runtime, writer_claim=claim)
        assert reopened.scheduler is not None
        assert await reopened.scheduler.reconcile_deliveries() == ()
        recovered = await reopened.delivery.get_publication(
            publication.life_event_occurrence_id
        )
        assert recovered is not None
        assert recovered.status == PublicationStatus.PUBLISHED
        assert recovered.life_event_sha256 == event_digest
        assert await reopened.delivery.awaiting_delivery() == ()

        context = b"<opportunity_available id='crash-window'/>"
        context_digest = _sha(context)
        await reopened.delivery.commit_exact(
            OpportunityDeliveryReceipt(
                receipt_id="opportunity:receipt:crash-window",
                occurrence_id=occurrence.occurrence_id,
                life_event_occurrence_id=recovered.life_event_occurrence_id,
                consumer_consciousness_instance_id="consciousness:heartbeat:crash",
                context_delivery_id="context:crash-window",
                final_request_id="request:crash-window",
                final_attempt_id="attempt:crash-window",
                exact_present=True,
                expected_bytes=len(context),
                effective_bytes=len(context),
                expected_sha256=context_digest,
                effective_sha256=context_digest,
                perceived_at=datetime.now(UTC).isoformat(),
            )
        )
        assert await reopened.scheduler.reconcile_deliveries() == (
            occurrence.occurrence_id,
        )
        await authority.manage_provider(
            _provider_command(
                "provider:crash-window",
                workflow,
                "crash-window-resume",
                action=ProviderAction.RESUME,
                expected_revision=2,
            )
        )
        assert await reopened.delivery.awaiting_delivery() == ()
        assert await reopened.scheduler.materialize_due() == ()
        assert await reopened.scheduler.list_occurrences(
            "opportunity:crash-window"
        ) == (occurrence,)


@pytest.mark.parametrize("schedule", [OpportunitySchedule.AT, OpportunitySchedule.INTERVAL])
@pytest.mark.parametrize("old_published", [False, True], ids=["pending", "published-unseen"])
async def test_configure_pending_opportunity_reschedules_exactly_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_published: bool,
    schedule: OpportunitySchedule,
) -> None:
    """A new explicit at time survives a stale, not-yet-seen activation."""
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        unclaimed, claimed, _ = await _open_ready(runtime)
        authority = unclaimed.authority
        scheduler = claimed.scheduler
        assert scheduler is not None
        assert unclaimed.delivery is not None
        delivery = unclaimed.delivery
        event_store = await open_life_event_store(runtime, initialize_schema=True)

        # Only this isolated scheduler's DB-clock seam is controlled. Storage
        # authority and its singleton lease keep their real validation paths.
        clock = datetime(2026, 9, 8, tzinfo=UTC)

        async def database_now(_session):
            return clock

        monkeypatch.setattr(scheduler, "_database_now", database_now)
        workflow = await _install_provider(authority, "provider:s4-reschedule")
        opportunity_id = "opportunity:s4-reschedule"
        old_due = clock - timedelta(seconds=1)
        opened = await authority.decide_opportunity(
            _registration_command(
                opportunity_id,
                "provider:s4-reschedule",
                workflow,
                "s4-open",
                schedule=OpportunitySchedule.AT,
                first_due_at=old_due.isoformat(),
            )
        )
        old_occurrences = await scheduler.materialize_due()
        assert len(old_occurrences) == 1
        old_occurrence = old_occurrences[0]
        assert old_occurrence.registration_revision == opened.revision
        old_publication = (await scheduler.pending_publications())[0]
        if old_published:
            event_sha256 = await _append_publication_event(
                runtime, old_publication, old_occurrence
            )
            old_publication = await scheduler.mark_published(
                old_publication.outbox_id,
                expected_revision=old_publication.revision,
                life_event_sha256=event_sha256,
            )
        old_event = await event_store.get_by_occurrence_id(
            old_publication.life_event_occurrence_id
        )
        assert (old_event is not None) is old_published
        old_event_digest = await event_store.occurrence_digest(
            old_publication.life_event_occurrence_id
        )
        assert await delivery.list_deliveries(opportunity_id) == ()

        new_due = clock + timedelta(seconds=20)
        configured = await authority.decide_opportunity(
            _registration_command(
                opportunity_id,
                "provider:s4-reschedule",
                workflow,
                "s4-explicit-reschedule",
                action=OpportunityAction.CONFIGURE,
                expected_revision=opened.revision,
                schedule=schedule,
                first_due_at=new_due.isoformat(),
                interval_seconds=30 if schedule == OpportunitySchedule.INTERVAL else 0,
                reason="Synthetic actor explicitly chooses this later time.",
            )
        )
        assert configured.revision == opened.revision + 1

        async def assert_old_history_preserved() -> None:
            assert await scheduler.get_occurrence(old_occurrence.occurrence_id) == (
                old_occurrence
            )
            current = await delivery.get_publication(
                old_publication.life_event_occurrence_id
            )
            assert current is not None
            if old_published:
                assert current == old_publication
            else:
                # Only the never-published outbox may be cancelled; its
                # occurrence and exact intended Life Event identity remain.
                assert current == replace(
                    old_publication,
                    status=PublicationStatus.CANCELLED,
                    revision=old_publication.revision + 1,
                    updated_at=current.updated_at,
                )
            assert await event_store.get_by_occurrence_id(
                old_publication.life_event_occurrence_id
            ) == old_event
            assert await event_store.occurrence_digest(
                old_publication.life_event_occurrence_id
            ) == old_event_digest
            assert await delivery.list_deliveries(opportunity_id) == ()

        # Follow the real pump ordering, including reconciliation before the
        # first scan. No exact receipt exists to advance the old activation.
        assert await scheduler.reconcile_deliveries() == ()
        assert await scheduler.materialize_due() == ()
        assert await scheduler.pending_publications() == ()
        await assert_old_history_preserved()
        clock = new_due - timedelta(microseconds=1)
        assert await scheduler.reconcile_deliveries() == ()
        assert await scheduler.materialize_due() == ()
        assert await scheduler.pending_publications() == ()

        clock = new_due
        assert await scheduler.reconcile_deliveries() == ()
        replacements = await scheduler.materialize_due()
        assert len(replacements) == 1, (
            "CONFIGURE must preserve the new due time after clearing the "
            "previous not-yet-seen activation"
        )
        replacement = replacements[0]
        assert replacement.occurrence_id != old_occurrence.occurrence_id
        assert replacement.opportunity_id == opportunity_id
        assert replacement.registration_revision == configured.revision
        assert replacement.scheduled_for == new_due.isoformat()
        assert replacement.available_at == new_due.isoformat()
        assert replacement.due_index == old_occurrence.due_index + 1
        publications = await scheduler.pending_publications()
        assert len(publications) == 1
        assert publications[0].occurrence_id == replacement.occurrence_id
        assert publications[0].status == PublicationStatus.PENDING
        assert publications[0].life_event_occurrence_id != (
            old_publication.life_event_occurrence_id
        )

        assert await scheduler.materialize_due() == ()
        clock += timedelta(seconds=1)
        assert await scheduler.reconcile_deliveries() == ()
        assert await scheduler.materialize_due() == ()
        assert await scheduler.pending_publications() == publications
        assert await scheduler.list_occurrences(opportunity_id) == (
            replacement,
            old_occurrence,
        )
        await assert_old_history_preserved()

        # Seeing the replacement advances only the technical schedule. AT
        # remains spent; INTERVAL next becomes available exactly one period later.
        new_digest = await _append_publication_event(
            runtime, publications[0], replacement
        )
        published = await scheduler.mark_published(
            publications[0].outbox_id,
            expected_revision=publications[0].revision,
            life_event_sha256=new_digest,
        )
        await delivery.commit_exact(
            _s4_exact_receipt(published, "replacement", clock)
        )
        assert await scheduler.reconcile_deliveries() == (replacement.occurrence_id,)
        clock = new_due + timedelta(seconds=30, microseconds=-1)
        assert await scheduler.materialize_due() == ()
        clock = new_due + timedelta(seconds=30)
        next_period = await scheduler.materialize_due()
        if schedule == OpportunitySchedule.INTERVAL:
            assert len(next_period) == 1
            assert next_period[0].registration_revision == configured.revision
            assert next_period[0].scheduled_for == clock.isoformat()
            assert next_period[0].due_index == replacement.due_index + 1
        else:
            assert next_period == ()
        assert await scheduler.materialize_due() == ()


def _s4_exact_receipt(
    publication: OpportunityPublication,
    identity: str,
    occurred_at: datetime,
) -> OpportunityDeliveryReceipt:
    """Construct content-free synthetic delivery proof, never a model call."""
    context = f"synthetic availability {publication.occurrence_id}".encode()
    digest = _sha(context)
    return OpportunityDeliveryReceipt(
        receipt_id=f"opportunity:receipt:s4:{identity}",
        occurrence_id=publication.occurrence_id,
        life_event_occurrence_id=publication.life_event_occurrence_id,
        consumer_consciousness_instance_id=_ACTOR,
        context_delivery_id=f"context:s4:{identity}",
        final_request_id=f"request:s4:{identity}",
        final_attempt_id=f"attempt:s4:{identity}",
        exact_present=True,
        expected_bytes=len(context),
        effective_bytes=len(context),
        expected_sha256=digest,
        effective_sha256=digest,
        perceived_at=occurred_at.isoformat(),
    )


@pytest.mark.parametrize("receipt_phase", ["after-cancel", "after-new-pending"])
async def test_reschedule_late_old_receipt_never_consumes_new_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt_phase: str,
) -> None:
    """Historical seen proof cannot consume the replacement occurrence."""
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        unclaimed, claimed, _ = await _open_ready(runtime)
        authority, delivery = unclaimed.authority, unclaimed.delivery
        scheduler = claimed.scheduler
        assert scheduler is not None and delivery is not None
        clock = datetime(2026, 9, 8, tzinfo=UTC)

        async def database_now(_session):
            return clock

        monkeypatch.setattr(scheduler, "_database_now", database_now)
        workflow = await _install_provider(authority, "provider:s4-late")
        command = _registration_command(
            "opportunity:s4-late",
            "provider:s4-late",
            workflow,
            "s4-late-open",
            schedule=OpportunitySchedule.AT,
            first_due_at=(clock - timedelta(seconds=1)).isoformat(),
        )
        await authority.decide_opportunity(command)
        old = (await scheduler.materialize_due())[0]
        publication = (await scheduler.pending_publications())[0]
        digest = await _append_publication_event(runtime, publication, old)
        published = await scheduler.mark_published(
            publication.outbox_id,
            expected_revision=publication.revision,
            life_event_sha256=digest,
        )
        new_due = clock + timedelta(seconds=20)
        configured = await authority.decide_opportunity(
            replace(
                command,
                occurrence_id="opportunity:registration-decision:s4-late-configure",
                action=OpportunityAction.CONFIGURE,
                expected_revision=1,
                first_due_at=new_due.isoformat(),
            )
        )
        assert await scheduler.materialize_due() == ()
        assert await scheduler.pending_publications() == ()
        receipt = _s4_exact_receipt(published, "late-old", clock)
        if receipt_phase == "after-cancel":
            await delivery.commit_exact(receipt)
            assert await scheduler.reconcile_deliveries() == ()

        clock = new_due
        replacements = await scheduler.materialize_due()
        assert len(replacements) == 1
        replacement = replacements[0]
        assert replacement.registration_revision == configured.revision
        assert replacement.scheduled_for == new_due.isoformat()
        current_publications = await scheduler.pending_publications()
        assert len(current_publications) == 1
        assert current_publications[0].occurrence_id == replacement.occurrence_id
        if receipt_phase == "after-new-pending":
            await delivery.commit_exact(receipt)

        # Replaying the old receipt is harmless before and after the new due.
        replay = await delivery.commit_exact(receipt)
        assert replay.record.idempotent_replay
        assert await scheduler.reconcile_deliveries() == ()
        clock += timedelta(seconds=60)
        assert await scheduler.materialize_due() == ()
        assert await scheduler.pending_publications() == current_publications
        assert await delivery.get_publication(published.life_event_occurrence_id) == (
            published
        )
        assert await scheduler.get_occurrence(old.occurrence_id) == old

        new_digest = await _append_publication_event(
            runtime, current_publications[0], replacement
        )
        new_published = await scheduler.mark_published(
            current_publications[0].outbox_id,
            expected_revision=current_publications[0].revision,
            life_event_sha256=new_digest,
        )
        await delivery.commit_exact(
            _s4_exact_receipt(new_published, "late-new", clock)
        )
        assert await scheduler.reconcile_deliveries() == (replacement.occurrence_id,)
        assert await scheduler.reconcile_deliveries() == ()
        assert await scheduler.materialize_due() == ()
        assert {
            item.receipt.occurrence_id
            for item in await delivery.list_deliveries(command.opportunity_id)
        } == {old.occurrence_id, replacement.occurrence_id}
        assert await scheduler.list_occurrences(command.opportunity_id) == (
            replacement,
            old,
        )


@pytest.mark.parametrize("stop_kind", ["pause", "close", "provider-pause"])
async def test_rescheduled_opportunity_stops_until_explicit_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop_kind: str,
) -> None:
    """Rescheduling cannot bypass current registration/provider stop state."""
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        await open_life_event_store(runtime, initialize_schema=True)
        unclaimed, claimed, _ = await _open_ready(runtime)
        authority, delivery = unclaimed.authority, unclaimed.delivery
        scheduler = claimed.scheduler
        assert scheduler is not None and delivery is not None
        clock = datetime(2026, 9, 8, tzinfo=UTC)

        async def database_now(_session):
            return clock

        monkeypatch.setattr(scheduler, "_database_now", database_now)
        workflow = await _install_provider(authority, "provider:s4-stop")
        command = _registration_command(
            "opportunity:s4-stop",
            "provider:s4-stop",
            workflow,
            "s4-stop-open",
            schedule=OpportunitySchedule.AT,
            first_due_at=(clock - timedelta(seconds=1)).isoformat(),
        )
        await authority.decide_opportunity(command)
        old = (await scheduler.materialize_due())[0]
        old_publication = (await scheduler.pending_publications())[0]
        new_due = clock + timedelta(seconds=20)
        configured_command = replace(
            command,
            occurrence_id="opportunity:registration-decision:s4-stop-configure",
            action=OpportunityAction.CONFIGURE,
            expected_revision=1,
            first_due_at=new_due.isoformat(),
        )
        configured = await authority.decide_opportunity(configured_command)
        if stop_kind == "provider-pause":
            await authority.manage_provider(
                _provider_command(
                    command.provider_id,
                    workflow,
                    "s4-stop-provider-pause",
                    action=ProviderAction.PAUSE,
                    expected_revision=1,
                )
            )
        else:
            await authority.decide_opportunity(
                replace(
                    configured_command,
                    occurrence_id=f"opportunity:registration-decision:s4-{stop_kind}",
                    action=OpportunityAction(stop_kind),
                    expected_revision=configured.revision,
                )
            )

        clock = new_due
        assert await scheduler.reconcile_deliveries() == ()
        assert await scheduler.materialize_due() == ()
        assert await scheduler.pending_publications() == ()
        assert await delivery.awaiting_delivery() == ()
        cancelled = await delivery.get_publication(
            old_publication.life_event_occurrence_id
        )
        assert cancelled is not None
        assert cancelled.status == PublicationStatus.CANCELLED
        assert await scheduler.get_occurrence(old.occurrence_id) == old
        clock += timedelta(seconds=30)
        assert await scheduler.materialize_due() == ()

        if stop_kind == "close":
            registration = await authority.get_opportunity(command.opportunity_id)
            assert registration is not None
            assert registration.status == OpportunityStatus.CLOSED
            assert await scheduler.list_occurrences(command.opportunity_id) == (old,)
            return
        if stop_kind == "provider-pause":
            await authority.manage_provider(
                _provider_command(
                    command.provider_id,
                    workflow,
                    "s4-stop-provider-resume",
                    action=ProviderAction.RESUME,
                    expected_revision=2,
                )
            )
            expected_revision = configured.revision
        else:
            resumed = await authority.decide_opportunity(
                replace(
                    configured_command,
                    occurrence_id="opportunity:registration-decision:s4-stop-resume",
                    action=OpportunityAction.RESUME,
                    expected_revision=configured.revision + 1,
                )
            )
            expected_revision = resumed.revision
        replacements = await scheduler.materialize_due()
        assert len(replacements) == 1
        assert replacements[0].registration_revision == expected_revision
        assert replacements[0].scheduled_for == new_due.isoformat()
        assert replacements[0].occurrence_id != old.occurrence_id
        assert await scheduler.materialize_due() == ()


async def test_reschedule_survives_storage_runtime_close_and_new_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Close/reopen the actual isolated engine, not just its store wrappers."""
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        await open_life_event_store(runtime, initialize_schema=True)
        unclaimed, claimed, old_claim = await _open_ready(runtime)
        authority, scheduler = unclaimed.authority, claimed.scheduler
        assert scheduler is not None
        clock = datetime(2026, 9, 8, tzinfo=UTC)

        async def database_now(_session):
            return clock

        monkeypatch.setattr(scheduler, "_database_now", database_now)
        workflow = await _install_provider(authority, "provider:s4-reopen")
        command = _registration_command(
            "opportunity:s4-reopen",
            "provider:s4-reopen",
            workflow,
            "s4-reopen-open",
            schedule=OpportunitySchedule.AT,
            first_due_at=(clock - timedelta(seconds=1)).isoformat(),
        )
        await authority.decide_opportunity(command)
        old = (await scheduler.materialize_due())[0]
        new_due = clock + timedelta(seconds=20)
        configured = await authority.decide_opportunity(
            replace(
                command,
                occurrence_id="opportunity:registration-decision:s4-reopen-configure",
                action=OpportunityAction.CONFIGURE,
                expected_revision=1,
                first_due_at=new_due.isoformat(),
            )
        )
        assert await scheduler.materialize_due() == ()
        token = runtime.authority_token
        generation = runtime.generation
        assert token is not None and generation is not None
        old_engine = runtime.engine
        backend_identity = runtime.backend_identity
        await runtime.close()
        with pytest.raises(StorageRuntimeClosed):
            await scheduler.materialize_due()

        # Keep the existing generation/epoch/token. Do not activate another
        # authority or recreate the schema merely to make this test pass.
        reopened = await open_storage_backend(
            StorageFactorySettings(
                enabled=True,
                authoritative_backend=BackendKind.LOCAL,
                backend_generation=generation.generation_id,
                schema_version=1,
                authority_epoch=token.authority_epoch,
                authority_owner_id=token.owner_id,
                fencing_token_env="TEST_OPPORTUNITY_FENCE",
                local=LocalBackendSettings(
                    database_path=tmp_path / "life.sqlite3",
                    authority_state_path=tmp_path / "authority.json",
                ),
            ),
            environment={"TEST_OPPORTUNITY_FENCE": token.fencing_token},
        )
        try:
            assert reopened.engine is not old_engine
            assert reopened.backend_identity == backend_identity
            assert reopened.generation == generation
            renewed_authority = await reopened.renew_authority(lease_seconds=300)
            assert renewed_authority.authority_epoch == token.authority_epoch
            assert renewed_authority.owner_id == token.owner_id
            new_claim = await reopened.acquire_singleton_writer(
                namespace=OPPORTUNITY_SCHEDULER_CLAIM_NAMESPACE,
                state_key=OPPORTUNITY_SCHEDULER_CLAIM_STATE_KEY,
                owner_instance_id="opportunity-scheduler:s4-reopened",
                lease_seconds=120,
            )
            assert new_claim.lease_epoch > old_claim.lease_epoch
            renewed_claim = await reopened.renew_singleton_writer(
                new_claim, lease_seconds=120
            )
            assert renewed_claim.lease_epoch == new_claim.lease_epoch
            assert renewed_claim.owner_instance_id == new_claim.owner_instance_id
            stores = await open_opportunity_stores(
                reopened, writer_claim=renewed_claim, initialize_schema=False
            )
            restored_scheduler = stores.scheduler
            assert restored_scheduler is not None
            monkeypatch.setattr(restored_scheduler, "_database_now", database_now)
            assert await stores.authority.get_workflow(
                workflow.workflow_id, workflow.revision
            ) == workflow
            assert await restored_scheduler.get_occurrence(old.occurrence_id) == old
            clock = new_due - timedelta(microseconds=1)
            assert await restored_scheduler.reconcile_deliveries() == ()
            assert await restored_scheduler.materialize_due() == ()
            clock = new_due
            replacements = await restored_scheduler.materialize_due()
            assert len(replacements) == 1
            assert replacements[0].registration_revision == configured.revision
            assert replacements[0].scheduled_for == new_due.isoformat()
            assert replacements[0].occurrence_id != old.occurrence_id
            assert await restored_scheduler.materialize_due() == ()
            assert await restored_scheduler.list_occurrences(command.opportunity_id) == (
                replacements[0],
                old,
            )
        finally:
            await reopened.close()


async def _s4_schedule_snapshot(
    runtime: StorageBackendRuntime,
    opportunity_id: str,
) -> dict[str, list[dict[str, object]]]:
    """Read exact synthetic business rows in one fenced transaction."""
    snapshot = {}
    async with runtime.unit_of_work() as uow:
        for name, table, order in (
            ("occurrences", "opportunity_occurrences", "position"),
            ("publications", "opportunity_publication_outbox", "outbox_id"),
            ("activation", "opportunity_activation_states", "opportunity_id"),
        ):
            rows = await uow.session.execute(
                text(
                    f"SELECT * FROM {table} WHERE opportunity_id=:identity ORDER BY {order}"
                ),
                {"identity": opportunity_id},
            )
            snapshot[name] = [dict(row) for row in rows.mappings()]
    return snapshot


async def test_reschedule_rejects_released_scheduler_claim_without_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A still-open old owner cannot write after another claim epoch starts."""
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        await open_life_event_store(runtime, initialize_schema=True)
        unclaimed, claimed, old_claim = await _open_ready(runtime)
        authority, old_scheduler = unclaimed.authority, claimed.scheduler
        assert old_scheduler is not None
        clock = datetime(2026, 9, 8, tzinfo=UTC)

        async def database_now(_session):
            return clock

        monkeypatch.setattr(old_scheduler, "_database_now", database_now)
        workflow = await _install_provider(authority, "provider:s4-owner")
        command = _registration_command(
            "opportunity:s4-owner",
            "provider:s4-owner",
            workflow,
            "s4-owner-open",
            schedule=OpportunitySchedule.AT,
            first_due_at=(clock - timedelta(seconds=1)).isoformat(),
        )
        await authority.decide_opportunity(command)
        old = (await old_scheduler.materialize_due())[0]
        new_due = clock + timedelta(seconds=20)
        configured = await authority.decide_opportunity(
            replace(
                command,
                occurrence_id="opportunity:registration-decision:s4-owner-configure",
                action=OpportunityAction.CONFIGURE,
                expected_revision=1,
                first_due_at=new_due.isoformat(),
            )
        )
        assert await runtime.release_singleton_writer(old_claim)
        new_claim = await runtime.acquire_singleton_writer(
            namespace=OPPORTUNITY_SCHEDULER_CLAIM_NAMESPACE,
            state_key=OPPORTUNITY_SCHEDULER_CLAIM_STATE_KEY,
            owner_instance_id="opportunity-scheduler:s4-new-owner",
            lease_seconds=120,
        )
        assert new_claim.lease_epoch > old_claim.lease_epoch
        assert new_claim.owner_instance_id != old_claim.owner_instance_id
        # The underlying runtime is still valid; only the old claim is stale.
        await runtime.validate_writer()
        before = await _s4_schedule_snapshot(runtime, command.opportunity_id)
        clock = new_due
        with pytest.raises(SingletonWriterClaimLost):
            await old_scheduler.materialize_due()
        assert await _s4_schedule_snapshot(runtime, command.opportunity_id) == before

        current = await open_opportunity_stores(
            runtime, writer_claim=new_claim, initialize_schema=False
        )
        scheduler = current.scheduler
        assert scheduler is not None
        monkeypatch.setattr(scheduler, "_database_now", database_now)
        replacements = await scheduler.materialize_due()
        assert len(replacements) == 1
        assert replacements[0].registration_revision == configured.revision
        assert replacements[0].scheduled_for == new_due.isoformat()
        assert replacements[0].occurrence_id != old.occurrence_id
        assert await scheduler.materialize_due() == ()
        after = await _s4_schedule_snapshot(runtime, command.opportunity_id)
        with pytest.raises(SingletonWriterClaimLost):
            await old_scheduler.materialize_due()
        assert await _s4_schedule_snapshot(runtime, command.opportunity_id) == after


@pytest.mark.parametrize("failure_type", [RuntimeError, asyncio.CancelledError])
async def test_reschedule_pending_cancellation_rolls_back_the_entire_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[BaseException],
) -> None:
    """Failure after outbox SQL but before activation SQL rolls back both."""
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        await open_life_event_store(runtime, initialize_schema=True)
        unclaimed, claimed, _ = await _open_ready(runtime)
        authority, scheduler = unclaimed.authority, claimed.scheduler
        assert scheduler is not None
        clock = datetime(2026, 9, 8, tzinfo=UTC)

        async def database_now(_session):
            return clock

        monkeypatch.setattr(scheduler, "_database_now", database_now)
        workflow = await _install_provider(authority, "provider:s4-rollback")
        command = _registration_command(
            "opportunity:s4-rollback",
            "provider:s4-rollback",
            workflow,
            "s4-rollback-open",
            schedule=OpportunitySchedule.AT,
            first_due_at=(clock - timedelta(seconds=1)).isoformat(),
        )
        await authority.decide_opportunity(command)
        old = (await scheduler.materialize_due())[0]
        old_publication = (await scheduler.pending_publications())[0]
        new_due = clock + timedelta(seconds=20)
        configured = await authority.decide_opportunity(
            replace(
                command,
                occurrence_id="opportunity:registration-decision:s4-rollback-configure",
                action=OpportunityAction.CONFIGURE,
                expected_revision=1,
                first_due_at=new_due.isoformat(),
            )
        )
        before = await _s4_schedule_snapshot(runtime, command.opportunity_id)
        original_cancel = scheduler._cancel_invalid_pending
        observed_cancelled_sql = False

        async def fail_between_projection_updates(session, now):
            original_execute = session.execute

            async def execute_with_failure(statement, *args, **kwargs):
                nonlocal observed_cancelled_sql
                if str(statement).lstrip().startswith(
                    "UPDATE opportunity_activation_states"
                ):
                    row = (
                        await original_execute(
                            text(
                                "SELECT status, revision FROM opportunity_publication_outbox "
                                "WHERE outbox_id=:outbox_id"
                            ),
                            {"outbox_id": old_publication.outbox_id},
                        )
                    ).mappings().one()
                    assert row["status"] == PublicationStatus.CANCELLED.value
                    assert row["revision"] == old_publication.revision + 1
                    observed_cancelled_sql = True
                    raise failure_type("synthetic failure before activation update")
                return await original_execute(statement, *args, **kwargs)

            # Patch only this transaction's actual AsyncSession, not a global
            # SQLAlchemy class or the authority/claim validation boundary.
            with monkeypatch.context() as session_patch:
                session_patch.setattr(session, "execute", execute_with_failure)
                await original_cancel(session, now)

        clock = new_due
        with monkeypatch.context() as scheduler_patch:
            scheduler_patch.setattr(
                scheduler, "_cancel_invalid_pending", fail_between_projection_updates
            )
            with pytest.raises(
                failure_type, match="synthetic failure before activation update"
            ):
                await scheduler.materialize_due()
        assert observed_cancelled_sql
        assert await _s4_schedule_snapshot(runtime, command.opportunity_id) == before

        replacements = await scheduler.materialize_due()
        assert len(replacements) == 1
        assert replacements[0].registration_revision == configured.revision
        assert replacements[0].scheduled_for == new_due.isoformat()
        assert replacements[0].occurrence_id != old.occurrence_id
        assert await scheduler.materialize_due() == ()
        assert await scheduler.list_occurrences(command.opportunity_id) == (
            replacements[0],
            old,
        )
        assert unclaimed.delivery is not None
        cancelled = await unclaimed.delivery.get_publication(
            old_publication.life_event_occurrence_id
        )
        assert cancelled is not None
        assert cancelled.status == PublicationStatus.CANCELLED
        assert cancelled.revision == old_publication.revision + 1


async def test_late_publication_ack_and_seen_do_not_replace_rescheduled_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recover an already-published old fact without retaking new activation."""
    async with _local_runtime(tmp_path) as runtime:
        await _register_actor(runtime)
        event_store = await open_life_event_store(runtime, initialize_schema=True)
        unclaimed, claimed, _ = await _open_ready(runtime)
        authority, delivery = unclaimed.authority, unclaimed.delivery
        scheduler = claimed.scheduler
        assert scheduler is not None and delivery is not None
        clock = datetime(2026, 9, 8, tzinfo=UTC)

        async def database_now(_session):
            return clock

        monkeypatch.setattr(scheduler, "_database_now", database_now)
        workflow = await _install_provider(authority, "provider:s4-late-ack")
        command = _registration_command(
            "opportunity:s4-late-ack",
            "provider:s4-late-ack",
            workflow,
            "s4-late-ack-open",
            schedule=OpportunitySchedule.AT,
            first_due_at=(clock - timedelta(seconds=1)).isoformat(),
        )
        await authority.decide_opportunity(command)
        old = (await scheduler.materialize_due())[0]
        old_publication = (await scheduler.pending_publications())[0]
        old_digest = await _append_publication_event(runtime, old_publication, old)
        event_before = await event_store.get_by_occurrence_id(
            old_publication.life_event_occurrence_id
        )
        digest_before = await event_store.occurrence_digest(
            old_publication.life_event_occurrence_id
        )
        assert event_before is not None and digest_before is not None

        new_due = clock + timedelta(seconds=20)
        configured = await authority.decide_opportunity(
            replace(
                command,
                occurrence_id="opportunity:registration-decision:s4-late-ack-configure",
                action=OpportunityAction.CONFIGURE,
                expected_revision=1,
                first_due_at=new_due.isoformat(),
            )
        )
        # Deliberately model the already-in-flight publisher, without running
        # recovery first: its old ack arrives after the new pending is durable.
        assert await scheduler.materialize_due() == ()
        cancelled = await delivery.get_publication(
            old_publication.life_event_occurrence_id
        )
        assert cancelled is not None
        assert cancelled.status == PublicationStatus.CANCELLED
        clock = new_due
        replacement = (await scheduler.materialize_due())[0]
        assert replacement.registration_revision == configured.revision
        new_publications = await scheduler.pending_publications()
        assert len(new_publications) == 1
        assert new_publications[0].occurrence_id == replacement.occurrence_id
        activation_before = (
            await _s4_schedule_snapshot(runtime, command.opportunity_id)
        )["activation"]

        restored = await scheduler.mark_published(
            old_publication.outbox_id,
            expected_revision=old_publication.revision,
            life_event_sha256=old_digest,
        )
        assert restored.status == PublicationStatus.PUBLISHED
        assert restored.life_event_sha256 == old_digest
        assert restored.revision == old_publication.revision + 2
        assert (
            await _s4_schedule_snapshot(runtime, command.opportunity_id)
        )["activation"] == activation_before
        assert await scheduler.pending_publications() == new_publications
        assert await scheduler.mark_published(
            old_publication.outbox_id,
            expected_revision=old_publication.revision,
            life_event_sha256=old_digest,
        ) == restored

        await delivery.commit_exact(_s4_exact_receipt(restored, "late-ack-old", clock))
        assert await scheduler.reconcile_deliveries() == ()
        assert (
            await _s4_schedule_snapshot(runtime, command.opportunity_id)
        )["activation"] == activation_before
        assert await scheduler.pending_publications() == new_publications
        assert await scheduler.materialize_due() == ()
        assert await scheduler.get_occurrence(old.occurrence_id) == old
        assert await event_store.get_by_occurrence_id(
            old_publication.life_event_occurrence_id
        ) == event_before
        assert await event_store.occurrence_digest(
            old_publication.life_event_occurrence_id
        ) == digest_before

        new_digest = await _append_publication_event(
            runtime, new_publications[0], replacement
        )
        new_published = await scheduler.mark_published(
            new_publications[0].outbox_id,
            expected_revision=new_publications[0].revision,
            life_event_sha256=new_digest,
        )
        await delivery.commit_exact(
            _s4_exact_receipt(new_published, "late-ack-new", clock)
        )
        assert await scheduler.reconcile_deliveries() == (replacement.occurrence_id,)
        assert await scheduler.materialize_due() == ()
        assert await scheduler.list_occurrences(command.opportunity_id) == (
            replacement,
            old,
        )
