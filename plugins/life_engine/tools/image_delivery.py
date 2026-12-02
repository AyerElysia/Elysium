"""Prepare and send one generated image through an exact registered destination."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError

from src.app.plugin_system.base import BaseTool

from ..initiative.contracts import (
    GENERATED_IMAGE_PATH,
    InitiativeConflict,
    InitiativeOutreachCommand,
    InitiativeSurfaceUnavailable,
)
from ..initiative.direct_delivery import MAX_DIRECT_IMAGE_BYTES, resolve_direct_recipient
from ..initiative.reachability import resolve_reachable_surface
from ..proactive.tools import _decision_occurrence, _occurred_at, _service_actor, _source_instance, _source_occurrence
from ..storage.workspace_file_io import read_exact_bytes, run_workspace_file_io

if TYPE_CHECKING:
    from ..service.core import LifeEngineService


class ImageDeliveryUnavailable(ValueError):
    """The given addressing references cannot authorize directed delivery."""


class ImageGenerationResult(dict[str, Any]):
    """Keep structured details for the model and transport metadata for the caller."""

    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__(result)
        delivery = result.get("delivery", {})
        self.technical_outcome = {
            "delivered": "delivered",
            "failed": "delivery_failed",
            "unknown": "delivery_unknown",
            "suppressed": "suppressed",
            "pending": "delivery_pending",
        }.get(delivery.get("status"), "")
        self.delivery_receipt_sha256 = delivery.get("receipt_sha256", "")
        self.delivery_message_id = delivery.get("message_id", "")
        self.delivery_proof_status = (
            "durable" if self.technical_outcome == "delivered"
            and len(self.delivery_receipt_sha256) == 64 and self.delivery_message_id
            else ""
        )


@dataclass(frozen=True, slots=True)
class ImageDelivery:
    service: LifeEngineService
    command: InitiativeOutreachCommand
    recipient_sha256: str
    tool_call_id: str
    stream_id: str
    turn_key: str
    activity_id: str


async def prepare_image_delivery(
    tool: BaseTool, *, audience_ref: str, surface_ref: str,
) -> ImageDelivery:
    """Bind an explicit pair and the tool activity before starting the image request."""
    if not isinstance(audience_ref, str) or not isinstance(surface_ref, str):
        raise ImageDeliveryUnavailable("ImageDeliveryDestinationInvalid")
    try:
        service, actor = _service_actor(tool)
        if actor != "chat_global" or str(getattr(tool, "_runtime_task_name", "")).strip() == "core":
            raise ImageDeliveryUnavailable("ImageDeliveryRequiresMainConsciousness")
        source = _source_occurrence(tool, personal_opportunity=True)
        command = InitiativeOutreachCommand(
            occurrence_id=_decision_occurrence(tool, source),
            actor_consciousness_instance_id=actor,
            source_instance_id=_source_instance(tool, actor),
            source_occurrence_ids=(source,),
            causation_occurrence_id=source,
            audience_ref=audience_ref,
            surface_ref=surface_ref,
            public_intention="发送这次生成的图片。",
            occurred_at=_occurred_at(tool),
        )
        destination = await resolve_reachable_surface(
            audience_ref=command.audience_ref, surface_ref=command.surface_ref,
        )
        recipient = await resolve_direct_recipient(
            audience_ref=command.audience_ref, surface_ref=command.surface_ref,
            stream_id=destination.stream_id,
        )
    except InitiativeSurfaceUnavailable as exc:
        raise ImageDeliveryUnavailable("ImageDeliveryDestinationUnavailable") from exc
    except ImageDeliveryUnavailable:
        raise
    except (ValueError, RuntimeError, OSError, SQLAlchemyError) as exc:
        raise ImageDeliveryUnavailable("ImageDeliverySourceOrDestinationInvalid") from exc

    extra = getattr(tool.trigger_message, "extra", {}) or {}
    scope = extra.get("life_turn_scope")
    scope = scope if isinstance(scope, dict) else {}
    activities = scope.get("conscious_activity_ids")
    activities = activities if isinstance(activities, dict) else {}
    return ImageDelivery(
        service=service, command=command, recipient_sha256=recipient.recipient_sha256,
        tool_call_id=tool._tool_call_id,
        stream_id=str(scope.get("stream_id") or tool.get_current_stream_id()),
        turn_key=str(scope.get("turn_key") or ""),
        activity_id=str(activities.get(tool._tool_call_id) or ""),
    )


async def send_generated_image(destination: ImageDelivery, *, path: Path) -> dict[str, Any]:
    """Send the exact locally saved bytes and report the platform receipt independently."""
    workspace = destination.service.workspace_directory
    try:
        relative = path.relative_to(workspace).as_posix()
        if GENERATED_IMAGE_PATH.fullmatch(relative) is None:
            raise ValueError("expected a generated image path")
        data = await run_workspace_file_io(
            read_exact_bytes, workspace, relative, max_bytes=MAX_DIRECT_IMAGE_BYTES,
        )
        if not data:
            return {"status": "failed", "error": "GeneratedImageUnavailable"}
    except (OSError, RuntimeError, ValueError):
        return {"status": "failed", "error": "GeneratedImageUnavailable"}

    try:
        result = await destination.service.send_initiative_outreach(
            destination.command,
            content=f"[图片] {path.name}",
            image_path=relative,
            image_sha256=hashlib.sha256(data).hexdigest(),
            prepared_recipient_sha256=destination.recipient_sha256,
            origin_tool_call_id=destination.tool_call_id,
            origin_stream_id=destination.stream_id,
            origin_turn_key=destination.turn_key,
            origin_conscious_activity_id=destination.activity_id,
        )
    except InitiativeSurfaceUnavailable:
        return {"status": "failed", "error": "ImageDeliveryDestinationChanged"}
    except InitiativeConflict:
        return {"status": "unknown", "error": "ImageDeliveryConflict"}
    except (ValueError, RuntimeError, OSError, SQLAlchemyError):
        return {"status": "unknown", "error": "ImageDeliveryUnconfirmed"}

    outcome = result.get("expression_outcome")
    if outcome == "spoke":
        return {
            "status": "delivered", "platform": result["platform"],
            "message_id": result["delivery_message_id"],
            "receipt_sha256": result["delivery_receipt_sha256"],
        }
    status = {
        "failed": "failed", "suppressed": "suppressed", "delivery_unknown": "unknown",
    }.get(outcome, "pending")
    return {"status": status, "platform": result["platform"]}
