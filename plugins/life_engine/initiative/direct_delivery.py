"""Deliver prepared outreach to an exact registered destination."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select

from src.core.models.message import Message, MessageType
from src.core.models.sql_alchemy import ChatStreams, PersonInfo
from src.core.transport.message_receive.converter import _is_internal_target_id
from src.core.transport.message_send import get_message_sender
from src.kernel.db import get_db_session

from ..storage.workspace_file_io import read_exact_bytes, run_workspace_file_io
from .contracts import (
    InitiativeOutreachCommand,
    InitiativeOutreachOutcome,
    InitiativeSurfaceUnavailable,
    ReachableSurface,
)
from .reachability import ReachabilityRow, project_reachable_surfaces

MAX_DIRECT_IMAGE_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class DirectRecipient:
    surface: ReachableSurface
    target_id: str

    @property
    def recipient_sha256(self) -> str:
        binding = json.dumps(
            [
                self.surface.stream_id,
                self.surface.platform,
                self.surface.chat_type,
                self.target_id,
            ],
            ensure_ascii=False,
        )
        return hashlib.sha256(binding.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class DirectDeliveryResult:
    outcome: InitiativeOutreachOutcome
    receipt_sha256: str = ""
    message_id: str = ""


async def resolve_direct_recipient(
    *,
    audience_ref: str,
    surface_ref: str,
    stream_id: str,
) -> DirectRecipient:
    """Read the exact registered pair and its address from one database row."""
    async with get_db_session() as session:
        result = await session.execute(
            select(
                ChatStreams.stream_id,
                ChatStreams.platform,
                ChatStreams.chat_type,
                ChatStreams.person_id,
                ChatStreams.group_id,
                ChatStreams.group_name,
                PersonInfo.person_id.label("registered_person_id"),
                PersonInfo.platform.label("person_platform"),
                PersonInfo.user_id,
                PersonInfo.canonical_person_key,
                PersonInfo.nickname,
                PersonInfo.cardname,
            )
            .outerjoin(PersonInfo, ChatStreams.person_id == PersonInfo.person_id)
            .where(ChatStreams.stream_id == stream_id)
        )
        row = result.one_or_none()
    unavailable = InitiativeSurfaceUnavailable(
        "selected destination is no longer registered for this audience"
    )
    if row is None:
        raise unavailable
    surfaces = project_reachable_surfaces(
        [
            ReachabilityRow(
                stream_id=row.stream_id,
                platform=row.platform,
                chat_type=row.chat_type,
                person_id=row.person_id,
                canonical_person_key=row.canonical_person_key or "",
                user_label=row.cardname or row.nickname or "",
                group_id=row.group_id or "",
                group_name=row.group_name or "",
                person_record_present=bool(row.registered_person_id),
            )
        ]
    )
    if not surfaces:
        raise unavailable
    surface = surfaces[0]
    if surface.audience_ref != audience_ref or surface.surface_ref != surface_ref:
        raise unavailable
    if surface.chat_type == "private":
        target_id = str(row.user_id or "").strip()
        if (
            row.person_platform != surface.platform
            or not target_id
            or _is_internal_target_id(target_id)
        ):
            raise unavailable
    else:
        target_id = str(row.group_id or "").strip()
        if not target_id:
            raise unavailable
    return DirectRecipient(surface=surface, target_id=target_id)


def _read_image_payload(workspace: Path, path: str, sha256: str) -> str:
    data = read_exact_bytes(workspace, path, expected_hash=sha256, max_bytes=MAX_DIRECT_IMAGE_BYTES)
    if not data:
        raise ValueError("generated image is empty")
    return base64.b64encode(data).decode("ascii")


async def send_direct_message(
    command: InitiativeOutreachCommand,
    recipient: DirectRecipient,
    *,
    action_id: str,
    workspace: Path | None = None,
) -> DirectDeliveryResult:
    """Use normal transport and classify the receipt without guessing delivery."""
    direct = command.direct_delivery
    if direct is None or direct.recipient_sha256 != recipient.recipient_sha256:
        raise InitiativeSurfaceUnavailable("outreach recipient binding has changed")
    surface = recipient.surface
    if surface.chat_type == "group":
        address = {
            "target_group_id": recipient.target_id,
            "target_group_name": surface.display_name,
        }
    else:
        address = {
            "target_user_id": recipient.target_id,
            "target_user_name": surface.display_name,
        }
    content = direct.content
    message_type = MessageType.TEXT
    if direct.image_path:
        if workspace is None:
            return DirectDeliveryResult("failed")
        try:
            content = await run_workspace_file_io(
                _read_image_payload, workspace, direct.image_path, direct.image_sha256,
            )
        except (OSError, RuntimeError, ValueError):
            return DirectDeliveryResult("failed")
        message_type = MessageType.IMAGE

    message = Message(
        message_id="initiative_direct_" + hashlib.sha256(action_id.encode()).hexdigest(),
        content=content,
        processed_plain_text=direct.content,
        message_type=message_type,
        platform=surface.platform,
        chat_type=surface.chat_type,
        stream_id=surface.stream_id,
        sender_role="bot",
        extra={
            **address,
            "initiative_outreach_occurrences": [command.occurrence_id],
            "initiative_outreach_action_id": action_id,
            "consciousness_instance_id": command.actor_consciousness_instance_id,
            "causation_id": command.causation_occurrence_id,
            "tool_call_id": direct.origin_tool_call_id or action_id,
            "origin_stream_id": direct.origin_stream_id,
            "origin_turn_key": direct.origin_turn_key,
            "conscious_activity_id": direct.origin_conscious_activity_id,
        },
    )
    await get_message_sender().send_message(message)
    status = message.extra.get("delivery_status")
    if status == "delivered":
        receipt_sha256 = message.extra.get("delivery_receipt_sha256")
        message_id = message.extra.get("delivery_message_id")
        if (
            message.extra.get("delivery_proof_status") == "durable"
            and isinstance(receipt_sha256, str)
            and isinstance(message_id, str)
            and receipt_sha256
            and message_id
        ):
            return DirectDeliveryResult("spoke", receipt_sha256, message_id)
        return DirectDeliveryResult("delivery_unknown")
    if status == "suppressed":
        return DirectDeliveryResult("suppressed")
    if status == "failed":
        return DirectDeliveryResult("failed")
    return DirectDeliveryResult("delivery_unknown")
