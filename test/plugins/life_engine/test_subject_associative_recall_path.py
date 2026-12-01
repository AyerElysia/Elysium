"""Read synthetic, persisted relations through recall and the exact file reader."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from plugins.life_engine.memory.living import SemanticRelation
from plugins.life_engine.memory.managed_documents import project_current_document
from plugins.life_engine.memory.service import LifeMemoryService
from plugins.life_engine.storage.subject_contracts import AppendSubjectDocumentVersion
from plugins.life_engine.tools.file_tools import LifeEngineReadFileTool
from test.plugins.life_engine.test_minimal_subject_file_continuity import _memory_plugin
from test.plugins.life_engine.test_subject_document_storage_contract import _local_store

pytestmark = pytest.mark.asyncio
QUERY = "s3isolatedindigoentry"


@asynccontextmanager
async def _open_memory(workspace, subject):
    memory = LifeMemoryService(
        workspace,
        vector_backend_enabled=False,
        index_worker_enabled=False,
        subject_document_store=subject,
        subject_document_store_required=True,
    )
    await memory.initialize()
    try:
        yield memory
    finally:
        await memory.close()


async def _write_fixture(subject, memory, name, body, *, previous=None):
    commit = await subject.append_version(
        AppendSubjectDocumentVersion(
            logical_path=f"life_engine_workspace/notes/association-path/{name}.md",
            expected_revision=1 if previous else 0,
            expected_head_version_id=previous.version_id if previous else "",
            content_bytes=body.encode(),
            occurrence_id=f"synthetic-path:{name}:{'update' if previous else 'create'}",
            recorded_by="synthetic-protocol-fixture",
            recorded_source=__name__,
            provenance_status="semantic_source_missing",
            encoding="utf-8",
            newline_style="lf",
            change_context={"synthetic": True},
        )
    )
    await project_current_document(memory, commit.version.document_id)
    return commit.version


async def _append_relation(memory, identity, source, target):
    return await memory.record_memory_semantic_relation(
        SemanticRelation(
            relation_id=identity,
            source_ref=source,
            target_ref=target,
            predicate="synthetic path",
            reason="Synthetic relation fixture.",
            actor="test-actor",
            consciousness_instance_id="test-actor",
            owner_subject_id="test-subject",
            recorded_at="2026-09-08T00:00:00+00:00",
            stream_scope="test:association-path",
        )
    )


async def _expand(memory, seeds, random_seed):
    return await memory.expand_living_document_associations(
        seeds,
        context_key="synthetic-path",
        random_seed=random_seed,
        limit=6,
        enable_semantic_relations=True,
        enable_corecall=False,
    )


@pytest.mark.parametrize("seed", (7, 29))
async def test_two_hop_recall_and_source_bytes_survive_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seed: int,
) -> None:
    async with _local_store(tmp_path) as (_, subject, _):
        plugin, _, _ = _memory_plugin(
            subject, data_root=tmp_path / "data", monkeypatch=monkeypatch
        )
        reader = LifeEngineReadFileTool(plugin=plugin)
        workspace = tmp_path / "memory"
        async with _open_memory(workspace, subject) as memory:
            entry = await _write_fixture(subject, memory, "entry", QUERY)
            bridge = await _write_fixture(
                subject, memory, "bridge", "A separate bridge document."
            )
            target = await _write_fixture(
                subject, memory, "target", "Original source: MANGO-41."
            )
            await _append_relation(
                memory,
                "entry-bridge",
                "subject-file:" + entry.document_id,
                "subject-file:" + bridge.document_id,
            )
            await _append_relation(
                memory,
                "bridge-target",
                "subject-file:" + bridge.document_id,
                "subject-file:" + target.document_id,
            )
            await _check_two_hops(memory, reader, entry, bridge, target, seed)

        async with _open_memory(workspace, subject) as reopened:
            await _check_two_hops(reopened, reader, entry, bridge, target, seed)


async def _check_two_hops(memory, reader, entry, bridge, target, seed):
    direct = await memory.search_memory(
        QUERY,
        top_k=1,
        enable_association=False,
        return_bundles=False,
    )
    assert [hit.document_id for hit in direct] == [entry.document_id]
    first = await _expand(memory, direct, seed)
    assert [hit.document_id for hit in first] == [entry.document_id, bridge.document_id]
    second = await _expand(memory, first, seed)
    assert [hit.document_id for hit in second] == [
        entry.document_id,
        bridge.document_id,
        target.document_id,
    ]
    hit = second[-1]
    ok, payload = await reader.execute(
        file_path=f"subject-file:{hit.document_id}@{hit.version_id}"
    )
    assert ok, payload
    assert payload["subject_version_id"] == target.version_id
    assert payload["file_content_sha256"] == target.content_hash
    assert "MANGO-41" in payload["content"]


async def test_exact_relation_is_readable_without_following_a_new_file_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _local_store(tmp_path) as (_, subject, _):
        plugin, _, _ = _memory_plugin(
            subject, data_root=tmp_path / "data", monkeypatch=monkeypatch
        )
        reader = LifeEngineReadFileTool(plugin=plugin)
        workspace = tmp_path / "memory"
        async with _open_memory(workspace, subject) as memory:
            entry = await _write_fixture(subject, memory, "entry", QUERY)
            target = await _write_fixture(
                subject, memory, "target", "Original source: MANGO-41."
            )
            source_ref = f"subject-file:{entry.document_id}@{entry.version_id}"
            target_ref = f"subject-file:{target.document_id}@{target.version_id}"
            await _append_relation(memory, "historical", source_ref, target_ref)
            changed = await _write_fixture(
                subject, memory, "target", "Later source: LEMON-99.", previous=target
            )
            assert changed.version_id != target.version_id

        async with _open_memory(workspace, subject) as reopened:
            direct = await reopened.search_memory(
                QUERY,
                top_k=1,
                enable_association=False,
                return_bundles=False,
            )
            assert [hit.document_id for hit in direct] == [entry.document_id]
            # Current-document recall cannot widen a pinned link to its new head.
            assert await _expand(reopened, direct, 7) == direct
            exact = f"subject-file:{direct[0].document_id}@{direct[0].version_id}"
            history = await reopened.page_memory_semantic_relations(
                exact, current_only=True
            )
            assert len(history.relations) == 1
            ok, payload = await reader.execute(
                file_path=history.relations[0].target_ref
            )
            assert ok, payload
            assert payload["subject_version_id"] == target.version_id
            assert payload["file_content_sha256"] == target.content_hash
            assert "MANGO-41" in payload["content"]
            assert "LEMON-99" not in payload["content"]
