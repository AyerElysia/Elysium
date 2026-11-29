"""Literal tag citations are subject text, not additional JSON control frames."""

from __future__ import annotations

import json

import pytest

from plugins.life_engine.core.context_stewardship import (
    CHECKPOINT_CLOSE,
    CHECKPOINT_OPEN,
    CHECKPOINT_SCHEMA,
    HEARTBEAT_ARCHIVE_NAMESPACE,
    archive_context_groups,
    build_group_manifest,
    checkpoint_data,
    current_checkpoint_data,
)
from plugins.life_engine.service.heartbeat_rolling import (
    load_heartbeat_rolling,
    save_heartbeat_rolling,
)
from src.kernel.llm import ROLE, LLMPayload, Text
from test.plugins.life_engine.test_minimal_heartbeat_checkpoint import _service
from test.plugins.life_engine.test_model_checkpoint_boundary import _envelope


@pytest.mark.parametrize(
    "literal", ["", CHECKPOINT_OPEN, CHECKPOINT_CLOSE, CHECKPOINT_OPEN + CHECKPOINT_CLOSE],
)
async def test_real_checkpoint_retains_literal_tags_and_revision_after_reload(tmp_path, literal):
    service = _service(tmp_path)
    group = build_group_manifest([
        LLMPayload(ROLE.USER, Text("synthetic old group")),
        LLMPayload(ROLE.ASSISTANT, Text("synthetic old response")),
        LLMPayload(ROLE.USER, Text("synthetic current group")),
    ]).groups[0]
    continuity = "synthetic subject explanation cites literal markup: " + literal + "\r\n原文字节"
    checkpoint = LLMPayload(ROLE.ASSISTANT, Text(_envelope(
        text=continuity, revision=1, group_refs=(group.group_ref,),
    )))
    await archive_context_groups(
        [group], service=None, workspace_path=str(tmp_path),
        namespace=HEARTBEAT_ARCHIVE_NAMESPACE, local_subdir="heartbeat_context_archive",
    )
    await save_heartbeat_rolling(
        [LLMPayload(ROLE.USER, Text("synthetic current group")), checkpoint],
        service=service, workspace_path=str(tmp_path),
    )
    restored = await load_heartbeat_rolling(service=service, workspace_path=str(tmp_path))
    recognized = current_checkpoint_data(restored)
    assert recognized is not None
    assert recognized["continuity_text"].encode("utf-8") == continuity.encode("utf-8")
    assert recognized["revision"] == 1
    assert recognized["exact_archive"]["namespace"] == HEARTBEAT_ARCHIVE_NAMESPACE
    assert build_group_manifest(restored).current_checkpoint_revision == 1
    assert "synthetic old group" not in str(restored)
    archive = tmp_path / "runtime" / "heartbeat_context_archive" / f"{group.group_ref}.json"
    assert "synthetic old group" in archive.read_text(encoding="utf-8")


@pytest.mark.parametrize("damage", ["double_frame", "extra_json", "quoted_prefix", "suffix", "nested_frame"])
def test_json_checkpoint_framing_still_rejects_multiple_objects_or_external_text(damage):
    body = json.dumps({"schema": CHECKPOINT_SCHEMA, "continuity_text": "synthetic quote"})
    valid = CHECKPOINT_OPEN + "\n" + body + "\n" + CHECKPOINT_CLOSE
    malformed = {
        "double_frame": valid + "\n" + valid,
        "extra_json": CHECKPOINT_OPEN + "\n" + body + "\n" + body + "\n" + CHECKPOINT_CLOSE,
        "quoted_prefix": "synthetic ordinary quotation: " + valid,
        "suffix": valid + "\nsynthetic ordinary suffix",
        "nested_frame": CHECKPOINT_OPEN + "\n" + valid + "\n" + CHECKPOINT_CLOSE,
    }[damage]
    assert checkpoint_data(LLMPayload(ROLE.ASSISTANT, [Text(malformed)])) is None

