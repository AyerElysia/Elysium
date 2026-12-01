from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.core.context_compaction import (
    SUMMARY_CLOSE,
    SUMMARY_INTRO,
    SUMMARY_OPEN,
    is_summary_payload,
)
from plugins.life_engine.core.context_stewardship import (
    ContextStewardshipError,
    archive_context_groups,
    build_group_manifest,
    read_context_group_archive,
)
from plugins.life_engine.core.plugin import LifeEnginePlugin
from plugins.life_engine.service.tool_manifests import get_tool_manifest
from plugins.life_engine.storage.runtime_contracts import RuntimeStateConflict
from src.kernel.llm import ROLE, LLMPayload, ReasoningText, Text, ToolCall, ToolResult
from src.kernel.storage import canonical_json


def _estimate(payloads: list[LLMPayload] | tuple[LLMPayload, ...]) -> int:
    return len(str(payloads).encode("utf-8"))


def _conversation() -> list[LLMPayload]:
    return [
        LLMPayload(ROLE.SYSTEM, [Text("system contract")]),
        LLMPayload(ROLE.USER, [Text("old-user-one")]),
        LLMPayload(ROLE.ASSISTANT, [Text("old-assistant-one")]),
        LLMPayload(ROLE.USER, [Text("old-user-two")]),
        LLMPayload(ROLE.ASSISTANT, [Text("old-assistant-two")]),
        LLMPayload(ROLE.USER, [Text("current-user")]),
    ]


def test_manifest_is_stable_and_excludes_latest_inflight_group() -> None:
    payloads = _conversation()
    first = build_group_manifest(payloads)
    payloads.extend(
        [
            LLMPayload(
                ROLE.ASSISTANT,
                [ToolCall(id="current-call", name="current", args={"secret": "x"})],
            ),
            LLMPayload(
                ROLE.TOOL_RESULT,
                [ToolResult(value="current-result", call_id="current-call", name="current")],
            ),
        ]
    )
    second = build_group_manifest(payloads)
    assert first.source_manifest_sha256 == second.source_manifest_sha256
    assert [row.group_ref for row in first.groups] == [
        row.group_ref for row in second.groups
    ]


def test_group_archive_identity_includes_reasoning_replay_metadata() -> None:
    payloads = [
        LLMPayload(ROLE.USER, [Text("old-user")]),
        LLMPayload(
            ROLE.ASSISTANT,
            [
                ReasoningText(
                    "subject reasoning",
                    signature="provider-signature",
                    redacted_data="provider-redacted-data",
                ),
                Text("old-response"),
            ],
        ),
        LLMPayload(ROLE.USER, [Text("current")]),
    ]

    record = build_group_manifest(payloads).groups[0]
    reasoning = record.record["payloads"][1]["content"][0]

    assert reasoning == {
        "type": "reasoning_text",
        "text": "subject reasoning",
        "signature": "provider-signature",
        "redacted_data": "provider-redacted-data",
    }


@pytest.mark.asyncio
async def test_exact_archive_preserves_content_address_and_utf8_bytes(tmp_path: Path) -> None:
    payloads = [
        LLMPayload(ROLE.USER, [Text("精确归档-" + "爱莉希雅" * 200)]),
        LLMPayload(ROLE.ASSISTANT, [Text("完整回应")]),
        LLMPayload(ROLE.USER, [Text("current")]),
    ]
    record = build_group_manifest(payloads).groups[0]
    await archive_context_groups([record], service=None, workspace_path=str(tmp_path))
    archive = await read_context_group_archive(
        record.group_ref,
        service=None,
        workspace_path=str(tmp_path),
    )
    assert archive["record"] == record.record

    assert archive["group_sha256"] == record.group_ref.removeprefix("ctxg_")
    assert archive["utf8_bytes"] == len(canonical_json(record.record).encode("utf-8"))

    archive_path = tmp_path / "runtime" / "context_archive" / f"{record.group_ref}.json"
    archive_path.write_text("{}", encoding="utf-8")
    with pytest.raises(ContextStewardshipError, match="mismatch"):
        await read_context_group_archive(
            record.group_ref,
            service=None,
            workspace_path=str(tmp_path),
        )


@pytest.mark.asyncio
async def test_local_archive_is_idempotent_under_concurrent_writers(
    tmp_path: Path,
) -> None:
    record = build_group_manifest(_conversation()).groups[0]

    await asyncio.gather(
        *(
            archive_context_groups(
                [record],
                service=None,
                workspace_path=str(tmp_path),
            )
            for _ in range(8)
        )
    )

    archive = await read_context_group_archive(
        record.group_ref,
        service=None,
        workspace_path=str(tmp_path),
    )
    assert archive["record"] == record.record
    archive_dir = tmp_path / "runtime" / "context_archive"
    assert list(archive_dir.glob("*.tmp-*")) == []


@pytest.mark.asyncio
async def test_selected_store_archive_accepts_only_matching_cas_winner() -> None:
    record = build_group_manifest(_conversation()).groups[0]
    stored: dict[str, object] = {}

    class RacingStore:
        async def get_state(self, namespace: str, state_key: str):
            assert namespace == "life_chatter.context_archive"
            return stored.get(state_key)

        async def put_state(self, **kwargs):
            stored[kwargs["state_key"]] = SimpleNamespace(payload=kwargs["payload"])
            raise RuntimeStateConflict("simulated concurrent create")

    service = SimpleNamespace(runtime_state_store=lambda: RacingStore())
    await archive_context_groups([record], service=service, workspace_path="")

    stored[record.group_ref] = SimpleNamespace(payload={"schema": "wrong"})
    with pytest.raises(ContextStewardshipError, match="mismatch"):
        await archive_context_groups([record], service=service, workspace_path="")


@pytest.mark.asyncio
async def test_local_archive_fails_closed_without_explicit_workspace() -> None:
    record = build_group_manifest(_conversation()).groups[0]
    with pytest.raises(ContextStewardshipError, match="workspace_path is missing"):
        await archive_context_groups([record], service=None, workspace_path="")
    with pytest.raises(ContextStewardshipError, match="workspace_path is missing"):
        await read_context_group_archive(
            record.group_ref,
            service=None,
            workspace_path="",
        )
    with pytest.raises(ContextStewardshipError, match="group_ref is invalid"):
        await read_context_group_archive(
            "ctxg_" + "." * 64,
            service=None,
            workspace_path="/should/not/be/read",
        )


def test_internal_checkpoint_maintenance_is_not_exposed_as_a_chat_tool() -> None:
    config = LifeEngineConfig()
    config.chatter.enabled = True
    components = LifeEnginePlugin(config).get_components()
    component_names = {component.__name__ for component in components}
    chat_manifest = set(get_tool_manifest("chat"))

    assert "LifeAuthorSelfContinuityCheckpointAction" not in component_names
    assert "LifeReadContextGroupTool" not in component_names
    assert "action-author_self_continuity_checkpoint" not in chat_manifest
    assert "tool-read_context_group" not in chat_manifest


def test_retired_summary_is_still_recognized() -> None:
    legacy = LLMPayload(
        ROLE.USER,
        [Text(f"{SUMMARY_INTRO}\n{SUMMARY_OPEN}\nlegacy body\n{SUMMARY_CLOSE}")],
    )
    payloads = [legacy, *_conversation()[1:]]
    assert is_summary_payload(legacy)
    assert payloads[0] is legacy
    assert "legacy body" in legacy.content[0].text
