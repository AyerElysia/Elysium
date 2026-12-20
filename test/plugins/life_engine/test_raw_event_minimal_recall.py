"""Raw ingress, replay and exact occurrence identity without a Witness."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace


from plugins.life_engine.service.chat_events import build_chat_message_event
from plugins.life_engine.service.event_handler import LifeEngineMessageCollectorHandler
from plugins.life_engine.service.subconscious_ingest import (
    SUBCONSCIOUS_INGEST_CONSUMER_ID,
)
from src.core.components.types import EventType as TransportEventType
from src.core.models.media import MediaAttachment, MediaSegmentType
from src.kernel.event import EventDecision
from src.kernel.llm.payload.media import MediaRef

from .test_event_stream_simulation import InteractionLab, _message
from .test_event_stream_simulation import lab as lab


async def test_recent_raw_event_recalled_after_restart_without_witness(
    lab: InteractionLab,
) -> None:
    content = (
        "  RAW-RECENT-FIXTURE: engineering evidence only.\n" + "细节🪷" * 600 + "\n "
    )
    message = _message("raw-recent", content=content)
    service = lab.service
    assert service.plugin.config.memory_witness.enabled is False
    assert service._memory_service is None
    assert service._memory_witness_coordinator is None
    handler = LifeEngineMessageCollectorHandler(
        SimpleNamespace(plugin_name="life_engine", service=service)
    )
    decision, _ = await handler.execute(
        TransportEventType.ON_MESSAGE_RECEIVED.value,
        {"message": message},
    )
    assert decision is EventDecision.SUCCESS
    rows = await lab.store.read_since(0)
    assert len(rows) == 1
    occurrence_id = rows[0].occurrence_id
    assert rows[0].content == content

    # Simulate losing notification/checkpoint work, not losing authoritative data.
    lab.deferred.clear()
    restarted = lab.new_service()
    await restarted._load_runtime_context()
    restarted._event_history.clear()
    restarted._pending_events.clear()
    assert restarted._memory_service is None
    assert restarted._memory_witness_coordinator is None
    assert restarted._memory_witness_task_id is None
    before = await lab.store.consumer_cursor(SUBCONSCIOUS_INGEST_CONSUMER_ID)
    recovered = await lab.store.get_by_occurrence_id(occurrence_id)
    assert recovered is not None
    assert recovered.content == content
    assert await lab.store.consumer_cursor(SUBCONSCIOUS_INGEST_CONSUMER_ID) == before
    assert len(await lab.store.read_since(0)) == 1


async def test_media_attachment_descriptor_enters_ledger_and_survives_replay(
    lab: InteractionLab,
) -> None:
    attachment = MediaAttachment(
        MediaSegmentType.IMAGE,
        MediaRef.from_bytes(
            b"\x89PNG\r\n\x1a\nRAW-BYTES-NOT-IN-DESCRIPTOR",
            kind="image",
            mime_type="image/png",
            source_message_id="ledger-media-message",
        ),
        resource_id="media-ledger-1",
    )
    message = _message("ledger-media-message", attachments=[attachment])
    await lab.service.record_message(message)
    await lab.flush()

    rows = await lab.store.read_since(0)
    assert len(rows) == 1
    row = rows[0]
    descriptor = row.metadata["chat"]["attachments"][0]
    assert descriptor["metadata"]["resource_id"] == "media-ledger-1"
    assert "RAW-BYTES-NOT-IN-DESCRIPTOR" not in json.dumps(descriptor)
    assert "base64" not in json.dumps(descriptor).lower()

    replayed = await lab.store.get_by_occurrence_id(row.occurrence_id)
    assert replayed is not None
    assert replayed.metadata["chat"]["attachments"][0] == descriptor


async def test_ledger_keeps_distinct_occurrences_with_same_source_event_id(
    lab: InteractionLab,
) -> None:
    first = replace(
        build_chat_message_event(
            _message("shared-provider-id", content="First stream evidence"),
            direction="received",
        ),
        event_id="shared-source-event-id",
    )
    second = replace(
        build_chat_message_event(
            _message(
                "shared-provider-id",
                stream_id="simulation:stream-b",
                content="Second stream evidence",
            ),
            direction="received",
        ),
        event_id="shared-source-event-id",
    )
    assert first.occurrence_id != second.occurrence_id
    await lab.store.append_many([first, second])
    for event in (first, second):
        recovered = await lab.store.get_by_occurrence_id(event.occurrence_id)
        assert recovered is not None
        assert recovered.content == event.content
        assert recovered.stream_id == event.stream_id
