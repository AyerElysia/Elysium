"""Content-neutral adversarial contracts for continuity-memory convergence."""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from plugins.life_engine.memory.boundary import (
    MemoryBoundaryIntegrityError,
    MemoryBoundaryManifest,
    MemoryBoundaryNotFound,
    MemoryBoundaryReference,
    MemoryBoundaryRepository,
    MemoryBoundarySegment,
    MemoryBoundaryValidationError,
)
from plugins.life_engine.memory.continuity_health import (
    collect_continuity_memory_health,
)
from plugins.life_engine.memory.continuity_index import (
    DuplicateContinuityMemoryEntry,
    MalformedContinuityMemoryReference,
    diagnose_continuity_memory_index,
    parse_continuity_memory_index,
)
from plugins.life_engine.memory.service import LifeMemoryService
from plugins.life_engine.storage.subject_contracts import (
    SUBJECT_AUTHORITY_PATHS,
    SubjectAuthoritySnapshot,
    SubjectDocumentCommit,
    SubjectDocumentHead,
    SubjectDocumentVersion,
    subject_authority_logical_path,
    subject_revision_from_contents,
)

SUBJECT_REVISION = "a" * 64
BOUNDARY_ROOT = "b" * 64


class _SubjectStore:
    def __init__(self, contents: dict[str, bytes]) -> None:
        revision = subject_revision_from_contents(contents)  # type: ignore[arg-type]
        commits: dict[str, SubjectDocumentCommit] = {}
        for index, path in enumerate(SUBJECT_AUTHORITY_PATHS, start=1):
            content = contents[path]
            version_id = f"subject-version-{index}"
            logical_path = subject_authority_logical_path(path)
            commits[path] = SubjectDocumentCommit(
                version=SubjectDocumentVersion(
                    version_id=version_id,
                    document_id=f"subject-document-{index}",
                    logical_path=logical_path,
                    parent_version_id="",
                    occurrence_id=f"subject-occurrence-{index}",
                    semantic_actor_id="subject-test-actor",
                    semantic_source_id="continuity-adversarial-test",
                    occurred_at="2026-08-13T00:00:00+00:00",
                    recorded_by="test",
                    recorded_source="test",
                    recorded_at="2026-08-13T00:00:00+00:00",
                    provenance_status="complete",
                    content_bytes=content,
                    content_hash=hashlib.sha256(content).hexdigest(),
                    byte_length=len(content),
                    byte_fidelity="exact_bytes",
                    encoding="utf-8",
                    newline_style="LF",
                    change_context={},
                ),
                head=SubjectDocumentHead(
                    document_id=f"subject-document-{index}",
                    logical_path=logical_path,
                    declared_owner="subject-test-actor",
                    current_version_id=version_id,
                    revision=1,
                ),
            )
        self._snapshot = SubjectAuthoritySnapshot(  # type: ignore[arg-type]
            commits=commits,
            revision=revision,
        )

    async def read_subject_authority(self) -> SubjectAuthoritySnapshot:
        return self._snapshot


def _boundary_link(
    entry_id: str,
    *,
    artifact_id: str = "artifact-version-one",
    root_sha256: str = BOUNDARY_ROOT,
    anchor: str = "boundary anchor",
) -> str:
    return (
        f"[{anchor}](memory://boundary/{entry_id}@{artifact_id}"
        f"#sha256={root_sha256})"
    )


def _manifest() -> MemoryBoundaryManifest:
    private_body = "private boundary body with multibyte marker: 花"
    segment = MemoryBoundarySegment.create(
        segment_id="segment-adversarial",
        title="source segment",
        content=private_body,
        source_refs=("experience:adversarial",),
        source_occurrence_ids=("occurrence-adversarial",),
        scope="exact source only",
        visibility="private",
    )
    return MemoryBoundaryManifest(
        boundary_id="boundary-adversarial",
        manifest_revision=1,
        operation_occurrence_id="operation-adversarial",
        title="adversarial boundary",
        scope="exact boundary verification",
        current_meaning="meaning remains subject-authored",
        non_generalization="infrastructure does not generalize this material",
        actor_id="subject-test-actor",
        consciousness_instance_id="consciousness-adversarial",
        stream_scope="test:adversarial",
        decision_occurrence_id="decision-adversarial",
        source_occurrence_id="source-adversarial",
        subject_revision=SUBJECT_REVISION,
        segments=(segment,),
        visibility="private",
    )


def test_malformed_duplicate_markdown_reports_exact_utf8_offsets_without_body() -> None:
    prefix = "花✨ prefix\n"
    malformed = (
        "[unsafe](memory://boundary/%2e%2e@artifact-one#sha256="
        + BOUNDARY_ROOT
        + ")"
    )
    exact = (prefix + malformed).encode("utf-8")

    diagnostics = diagnose_continuity_memory_index(
        exact,
        subject_document_version_id="subject-memory-version",
        unified_subject_revision=SUBJECT_REVISION,
    )

    assert diagnostics.index.entries == ()
    assert len(diagnostics.issues) == 1
    assert diagnostics.issues[0].byte_offset == len(
        (prefix + "[unsafe](").encode("utf-8")
    )
    assert diagnostics.issues[0].error_type == "invalid_boundary_uri"
    assert malformed not in repr(diagnostics.issues)
    with pytest.raises(MalformedContinuityMemoryReference):
        parse_continuity_memory_index(
            exact,
            subject_document_version_id="subject-memory-version",
            unified_subject_revision=SUBJECT_REVISION,
        )

    duplicate = "\n".join(
        (
            _boundary_link("same-entry", artifact_id="artifact-one"),
            _boundary_link(
                "same-entry",
                artifact_id="artifact-two",
                root_sha256="c" * 64,
            ),
        )
    ).encode()
    with pytest.raises(DuplicateContinuityMemoryEntry, match="same-entry"):
        parse_continuity_memory_index(
            duplicate,
            subject_document_version_id="subject-memory-version",
            unified_subject_revision=SUBJECT_REVISION,
        )


def test_boundary_uri_rejects_ambiguous_and_hash_tampered_references() -> None:
    reference = MemoryBoundaryReference(
        boundary_id="boundary-adversarial",
        artifact_id="artifact-one",
        root_sha256=BOUNDARY_ROOT,
    )

    for hostile in (
        reference.uri + "?float=true",
        reference.uri.replace("boundary-adversarial", "%2e%2e"),
        reference.uri.replace("#sha256=", "#sha256=00"),
        reference.uri.replace("memory://", "Memory://"),
    ):
        with pytest.raises(MemoryBoundaryValidationError):
            MemoryBoundaryReference.parse(hostile)


async def test_health_is_not_healthy_when_any_boundary_is_unresolvable(
    tmp_path,
) -> None:
    memory = LifeMemoryService(tmp_path)
    memory._vector_backend_enabled = False
    await memory.initialize()
    try:
        living = memory._require_memory_storage().living
        stored = await MemoryBoundaryRepository(living).append(
            _manifest(),
            expected_head_revision=0,
        )
        missing = (
            "memory://boundary/boundary-missing@artifact-missing#sha256="
            + "e" * 64
        )
        malformed = (
            "memory://boundary/%2e%2e@artifact-hostile#sha256=" + "f" * 64
        )
        contents = {
            "SOUL.md": b"# subject fixture\n",
            "USER.md": b"# user fixture\n",
            "MEMORY.md": (
                "# memory fixture\n"
                f"[valid]({stored.exact_uri})\n"
                f"[missing]({missing})\n"
                f"[malformed]({malformed})\n"
            ).encode(),
        }

        health = await collect_continuity_memory_health(
            subject_store=_SubjectStore(contents),  # type: ignore[arg-type]
            living_store=living,
        )

        assert health["status"] == "degraded"
        assert health["index_entry_count"] == 2
        assert health["verified_boundary_count"] == 1
        assert health["broken_boundary_count"] == 1
        assert health["syntax_issue_count"] == 1
        assert health["unchecked_boundary_count"] == 0
        assert health["automatic_importance_judgment"] is False
        assert "private boundary body" not in repr(health)

        with pytest.raises(MemoryBoundaryNotFound):
            await MemoryBoundaryRepository(living).read_exact(missing)
        wrong_root = stored.exact_uri.rsplit("=", 1)[0] + "=" + "0" * 64
        with pytest.raises(MemoryBoundaryIntegrityError):
            await MemoryBoundaryRepository(living).read_exact(wrong_root)
    finally:
        await memory.close()
