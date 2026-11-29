"""Storage-only heartbeat checkpoint commit and fail-closed restart contracts.

Synthetic temporary workspaces only. The service constructor, runtime startup,
real model clients and formal databases are never used.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import plugins.life_engine.service.core as service_module
import plugins.life_engine.service.heartbeat_rolling as rolling_module
from plugins.life_engine.core.context_stewardship import (
    HEARTBEAT_ARCHIVE_NAMESPACE,
    ContextStewardshipError,
    archive_context_groups,
    build_group_manifest,
)
from plugins.life_engine.service.core import LifeEngineService
from plugins.life_engine.service.heartbeat_rolling import (
    HEARTBEAT_ROLLING_FILENAME,
    deserialize_rolling_payloads,
    load_heartbeat_rolling,
    save_heartbeat_rolling,
    snapshot_dict,
)
from src.kernel.llm import ROLE, LLMPayload, Text
from src.kernel.storage import canonical_json_sha256

from .test_model_checkpoint_boundary import _envelope


def _service(tmp_path):
    config = SimpleNamespace(
        settings=SimpleNamespace(
            workspace_path=str(tmp_path),
            heartbeat_timeout_seconds=10,
            heartbeat_interval_seconds=10,
        ),
        model=SimpleNamespace(task_name="synthetic-heartbeat"),
        chatter=SimpleNamespace(self_continuity_checkpoint_max_bytes=32 * 1024),
    )
    service = LifeEngineService.__new__(LifeEngineService)
    service._cfg = lambda: config
    service.runtime_state_store = lambda: None
    service.plugin = SimpleNamespace(config=config, service=service)
    return service


class _NeverSentRequest:
    def __init__(self):
        self.payloads = []
        self.sent = False

    def add_payload(self, payload):
        self.payloads.append(payload)

    async def send(self, **_kwargs):
        self.sent = True
        pytest.fail("a damaged heartbeat snapshot must fail before any model send")


@pytest.mark.parametrize(
    "damage", ["json", "digest", "unknown_payload", "unknown_part", "runtime", "archive"]
)
async def test_heartbeat_snapshot_damage_stops_before_model_send_or_empty_chain(
    tmp_path, monkeypatch, damage
):
    service = _service(tmp_path)
    group = build_group_manifest([
        LLMPayload(ROLE.USER, Text("synthetic first heartbeat")),
        LLMPayload(ROLE.ASSISTANT, Text("synthetic old heartbeat response")),
        LLMPayload(ROLE.USER, Text("synthetic current heartbeat")),
    ]).groups[0]
    await archive_context_groups(
        [group], service=None, workspace_path=str(tmp_path),
        namespace=HEARTBEAT_ARCHIVE_NAMESPACE, local_subdir="heartbeat_context_archive",
    )
    await save_heartbeat_rolling([
        LLMPayload(ROLE.USER, Text("synthetic retained historical heartbeat")),
        LLMPayload(ROLE.ASSISTANT, Text(_envelope(group_refs=(group.group_ref,)))),
    ], service=service, workspace_path=str(tmp_path))
    path = tmp_path / "runtime" / HEARTBEAT_ROLLING_FILENAME
    if damage == "json":
        path.write_text("{", encoding="utf-8")
    elif damage == "archive":
        archive = (
            tmp_path / "runtime" / "heartbeat_context_archive"
            / f"{group.group_ref}.json"
        )
        archive.unlink()
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
        if damage == "digest":
            data["payload_digest"] = "0" * 64
        elif damage == "runtime":
            data["runtime_key"] = "life_chatter.rolling_context"
        elif damage == "unknown_payload":
            data["payloads"][0]["role"] = "unsupported-role"
            data["payload_digest"] = canonical_json_sha256(data["payloads"])
        else:
            data["payloads"][0]["content"].append({"type": "unsupported-part"})
            data["payload_digest"] = canonical_json_sha256(data["payloads"])
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    before = path.read_bytes()
    request = _NeverSentRequest()

    async def synthetic_system_prompt():
        return "synthetic subject prompt for a storage-only test"

    service._build_heartbeat_system_prompt = synthetic_system_prompt
    service._get_nucleus_tools = list
    monkeypatch.setattr(service_module, "get_model_set_by_task", lambda _task: [])
    monkeypatch.setattr(service_module, "create_llm_request", lambda **_kwargs: request)
    with pytest.raises((RuntimeError, ContextStewardshipError)):
        await service._run_heartbeat_model("synthetic pending wake")
    assert not request.sent
    assert path.read_bytes() == before


def test_heartbeat_legacy_missing_runtime_key_is_explicitly_compatible():
    payloads = [LLMPayload(ROLE.USER, [Text("synthetic legacy input")])]
    raw = snapshot_dict(payloads)
    raw.pop("runtime_key")
    assert snapshot_dict(deserialize_rolling_payloads(raw)) == snapshot_dict(payloads)


async def test_heartbeat_local_save_reuses_synced_atomic_context_writer(tmp_path, monkeypatch):
    calls: list[str] = []
    write = rolling_module.write_synced_context_file

    def observed_write(path, text):
        calls.append(path.name)
        write(path, text)

    monkeypatch.setattr(rolling_module, "write_synced_context_file", observed_write)
    await save_heartbeat_rolling(
        [LLMPayload(ROLE.USER, [Text("synthetic synced heartbeat")])],
        service=None,
        workspace_path=str(tmp_path),
    )
    assert calls == [HEARTBEAT_ROLLING_FILENAME]


class _SharedHeartbeatStore:
    def __init__(self):
        self.record = None
        self.lose_reply = False

    async def get_state(self, _namespace, _state_key):
        return self.record

    async def put_state(self, **kwargs):
        from plugins.life_engine.storage.runtime_contracts import RuntimeStateConflict

        revision = self.record.revision if self.record is not None else 0
        if kwargs["expected_revision"] != revision:
            raise RuntimeStateConflict("synthetic heartbeat stale revision")
        self.record = SimpleNamespace(revision=revision + 1, payload=kwargs["payload"])
        if self.lose_reply:
            raise OSError("synthetic heartbeat lost commit reply")
        return self.record


async def test_heartbeat_selected_old_reader_cannot_overwrite_newer_head(tmp_path):
    from plugins.life_engine.storage.runtime_contracts import RuntimeStateConflict

    store = _SharedHeartbeatStore()
    first = SimpleNamespace(runtime_state_store=lambda: store)
    second = SimpleNamespace(runtime_state_store=lambda: store)
    assert await load_heartbeat_rolling(service=first, workspace_path=str(tmp_path)) == []
    assert await load_heartbeat_rolling(service=second, workspace_path=str(tmp_path)) == []
    winner = [LLMPayload(ROLE.USER, [Text("synthetic first writer head")])]
    stale = [LLMPayload(ROLE.USER, [Text("synthetic stale second writer head")])]
    await save_heartbeat_rolling(winner, service=first, workspace_path=str(tmp_path))
    with pytest.raises(RuntimeStateConflict, match="stale revision"):
        await save_heartbeat_rolling(stale, service=second, workspace_path=str(tmp_path))
    assert store.record.payload == snapshot_dict(winner)
    assert first._heartbeat_rolling_revision == 1
    assert second._heartbeat_rolling_revision == 0


async def test_heartbeat_lost_commit_reply_does_not_blindly_advance_revision(tmp_path):
    from plugins.life_engine.storage.runtime_contracts import RuntimeStateConflict

    store = _SharedHeartbeatStore()
    service = SimpleNamespace(runtime_state_store=lambda: store)
    payloads = [LLMPayload(ROLE.USER, [Text("synthetic committed head")])]
    assert await load_heartbeat_rolling(service=service, workspace_path=str(tmp_path)) == []
    store.lose_reply = True
    with pytest.raises(OSError, match="lost commit reply"):
        await save_heartbeat_rolling(payloads, service=service, workspace_path=str(tmp_path))
    assert service._heartbeat_rolling_revision == 0
    assert store.record.revision == 1
    store.lose_reply = False
    with pytest.raises(RuntimeStateConflict, match="stale revision"):
        await save_heartbeat_rolling([], service=service, workspace_path=str(tmp_path))
    assert store.record.payload == snapshot_dict(payloads)
    restored = await load_heartbeat_rolling(service=service, workspace_path=str(tmp_path))
    assert snapshot_dict(restored) == snapshot_dict(payloads)
    assert service._heartbeat_rolling_revision == 1
