"""Route due personal opportunities through the existing two agent loops."""

from __future__ import annotations

import hashlib
import time
from typing import Any

from src.kernel.logger import get_logger

from ..storage.runtime_contracts import RuntimeStateConflict
from .event_bus import LifeEvent

DELIVERY_NAMESPACE = "life.personal_opportunity.delivery"
_CARE_ROUTE_NAMESPACE = "life.personal_opportunity.care_route"
CARE_EMERGENCE_KIND = "care_emergence"
WAKE_RETRY_SECONDS = 120.0


class PersonalOpportunityInputChanged(RuntimeError):
    """The selected opportunity changed before its first model attempt."""


class PersonalOpportunities:
    """Shared scheduler binding; repositories own the meaning of each due fact."""

    def __init__(self, service: Any) -> None:
        from ..opportunity.appointments import AppointmentStore
        from .care_pool import CarePool
        from .opportunity_windows import DailyWindows
        from .silence_revisit import RevisitStore

        self.service = service
        self.ledger = service._get_life_event_store()
        self.state = service.runtime_state_store()
        if self.state is None:
            raise RuntimeError("PersonalOpportunitiesSelectedStorageRequired")
        config = service._cfg().opportunity
        timezone = config.schedule_timezone or config.appointment_timezone
        care_windows = config.care_windows
        self.appointments = AppointmentStore(self.state)
        self.care = CarePool(
            self.state,
            event_store=self.ledger,
            capacity=config.care_pool_capacity,
            quiet_min_minutes=config.care_quiet_min_minutes,
            quiet_max_minutes=config.care_quiet_max_minutes,
            schedule=(
                DailyWindows(timezone, care_windows, allow_full_day=True, reject_overlap=True)
                if care_windows is not None else None
            ),
            window_max_appearances=config.care_max_per_window,
        )
        self.revisit = (
            RevisitStore(
                self.ledger,
                silence_minutes=config.silence_revisit_minutes,
                default_delay_minutes=config.revisit_default_delay_minutes,
                delay_min_minutes=config.revisit_delay_min_minutes,
                delay_max_minutes=config.revisit_delay_max_minutes,
                prompt_path=service.workspace_directory / "REVISIT.md",
                timezone=timezone,
                blocked_windows=(
                    DailyWindows(timezone, config.revisit_blocked_windows)
                    if config.revisit_blocked_windows else None
                ),
            )
            if config.silence_revisit_enabled else None
        )
        self._queued_until: dict[str, float] = {}
        if config.revisit_blocked_windows or care_windows is not None:
            care_count = len(care_windows) if care_windows is not None else "legacy"
            get_logger("life_engine").info(
                f"主动机会时段已加载: timezone={timezone}, "
                f"revisit_blocked={len(config.revisit_blocked_windows)}, "
                f"care_windows={care_count}, care_max_per_window={config.care_max_per_window}"
            )

    async def latest_inbound(self) -> LifeEvent | None:
        return await self.ledger.latest_chat_global_inbound()

    async def poll(self) -> None:
        """Called by the selected opportunity scheduler owner."""
        now = time.monotonic()
        self._queued_until = {
            key: expiry for key, expiry in self._queued_until.items() if expiry > now
        }
        await self.appointments.poll(publish=self.ledger.append, deliver=self._deliver_appointment)
        if self.revisit is not None:
            event = await self.revisit.poll()
            if event is not None:
                await self._enqueue_chatter(event, "revisit", event.stream_id)
        review = await self.care.capacity_review()
        if review is not None and await self.heartbeat_current(review):
            await self.ledger.append(review)
            self.service._opportunity_wake_event.set()
        inbound = None
        if self.care.window_scheduling_enabled:
            # The Session suffix describes one appearance per request. Deliver
            # overdue draws in order, waiting for the prior receipt first.
            appearances = (await self.care.reserve_window_emergences())[:1]
        else:
            inbound = await self.latest_inbound()
            if inbound is None:
                return
            natural = await self.care.reserve_emergence(inbound)
            renewals = await self.care.due_renewals(inbound)
            appearances = (*renewals, natural)
        for emergence in appearances:
            if emergence is None or await self._has_seen(emergence):
                continue
            latest = await self.latest_inbound()
            if inbound is not None and (
                latest is None or latest.occurrence_id != inbound.occurrence_id
            ):
                return
            if await self.care.current_emergence(emergence, latest, first_delivery=True):
                stream_id = await self._bind_care_route(
                    emergence, latest.stream_id if latest is not None else "",
                )
                await self.ledger.append(emergence)
                if stream_id:
                    await self._enqueue_chatter(emergence, CARE_EMERGENCE_KIND, stream_id)
                else:
                    self.service._opportunity_wake_event.set()

    async def _active_care_stream(self, stream_id: str) -> str:
        from src.core.managers import get_stream_manager

        registry = getattr(self.service, "consciousness_registry", None)
        actor = registry.get("chat_global") if registry is not None else None
        if (
            not stream_id or actor is None or not actor.is_active
            or self.service._expression_instance_id_for_stream(stream_id) != "chat_global"
        ):
            return ""
        return stream_id if await get_stream_manager().get_stream_info(stream_id) else ""

    async def _care_route(self, event: LifeEvent) -> str | None:
        record = await self.state.get_state(_CARE_ROUTE_NAMESPACE, self._receipt_key(event))
        if record is None:
            return None
        stream_id = record.payload.get("stream_id")
        if record.payload.get("occurrence_id") != event.occurrence_id or not isinstance(stream_id, str):
            raise RuntimeError("PersonalOpportunityCareRouteInvalid")
        return stream_id

    async def _bind_care_route(self, event: LifeEvent, stream_id: str) -> str:
        """Persist the single consumer before publishing to either loop."""
        bound_stream = await self._care_route(event)
        if bound_stream is not None:
            return bound_stream
        if await self.ledger.get_by_occurrence_id(event.occurrence_id) is not None:
            # Legacy published rows already belonged to the heartbeat.
            return ""
        stream_id = await self._active_care_stream(stream_id)
        try:
            await self.state.put_state(
                namespace=_CARE_ROUTE_NAMESPACE,
                state_key=self._receipt_key(event),
                expected_revision=0,
                schema_version=1,
                payload={"occurrence_id": event.occurrence_id, "stream_id": stream_id},
            )
        except RuntimeStateConflict:
            bound_stream = await self._care_route(event)
            if bound_stream is None:
                raise
            return bound_stream
        return stream_id

    @staticmethod
    def _receipt_key(event: LifeEvent) -> str:
        return hashlib.sha256(event.occurrence_id.encode("utf-8")).hexdigest()

    async def _has_seen(self, event: LifeEvent) -> bool:
        return await self.state.get_state(DELIVERY_NAMESPACE, self._receipt_key(event)) is not None

    async def _record_seen(self, event: LifeEvent, *, target: str) -> None:
        key = self._receipt_key(event)
        writes = self._receipt_writes(event, target=target)
        if await self._has_seen(event):
            return
        try:
            if len(writes) == 1:
                await self.state.put_state(**writes[0])
            else:
                stages = [self.state._state_write(**write) for write in writes]

                async def commit(session: Any) -> None:
                    for stage in stages:
                        await stage(session)

                await self.ledger._write(commit)
        except RuntimeStateConflict:
            record = await self.state.get_state(DELIVERY_NAMESPACE, key)
            if record is None or record.payload != writes[0]["payload"]:
                raise

    def _receipt_writes(self, event: LifeEvent, *, target: str) -> tuple[dict[str, Any], ...]:
        exact = self._receipt_write(event, target=target)
        if self.is_care_emergence(event) and event.metadata.get("care_window_key"):
            return (exact, *self.care.delivery_receipt_writes(event, target=target))
        return (exact,)

    def _receipt_write(self, event: LifeEvent, *, target: str) -> dict[str, Any]:
        return {
            "namespace": DELIVERY_NAMESPACE,
            "state_key": self._receipt_key(event),
            "expected_revision": 0,
            "schema_version": 1,
            "payload": {"occurrence_id": event.occurrence_id, "target": target},
        }

    async def _deliver_appointment(self, event: LifeEvent) -> bool:
        if await self._has_seen(event):
            return True
        if event.metadata.get("target") == "heartbeat":
            self.service._opportunity_wake_event.set()
        else:
            stream_id = str(event.metadata.get("target_stream_id") or "")
            await self._enqueue_chatter(event, "appointment", stream_id)
        return False

    async def _enqueue_chatter(self, event: LifeEvent, kind: str, stream_id: str) -> None:
        if self._queued_until.get(event.occurrence_id, 0.0) > time.monotonic():
            return
        if not await self.chatter_current(event.occurrence_id, stream_id=stream_id):
            return
        if await self.service._wake_stream_for_personal_opportunity(
            event, kind=kind, stream_id=stream_id,
        ):
            self._queued_until[event.occurrence_id] = time.monotonic() + WAKE_RETRY_SECONDS

    async def chatter_current(
        self, occurrence_id: str, *, stream_id: str, already_delivered: bool = False,
    ) -> bool:
        from ..opportunity.appointments import is_appointment_event
        from .silence_revisit import SILENCE_REVISIT_EVENT

        if not stream_id or self.service._expression_instance_id_for_stream(stream_id) != "chat_global":
            return False
        event = await self.ledger.get_by_occurrence_id(occurrence_id)
        if event is None:
            return False
        if event.event_type == SILENCE_REVISIT_EVENT and self.revisit is not None:
            return await self.revisit.is_current(
                occurrence_id, stream_id=stream_id, require_pending=not already_delivered,
            )
        if self.is_care_emergence(event):
            return (
                await self._care_route(event) == stream_id
                and (already_delivered or not await self._has_seen(event))
                and await self.care.current_emergence(
                    event, await self.latest_inbound(), first_delivery=not already_delivered,
                )
            )
        if not is_appointment_event(event, target="chatter"):
            return False
        if event.metadata.get("target_stream_id") != stream_id:
            return False
        if already_delivered:
            return await self.appointments.is_current_revision(event)
        return not await self._has_seen(event) and await self.appointments.is_current(event)

    async def record_chatter_seen(self, occurrence_id: str, *, stream_id: str) -> None:
        from ..opportunity.appointments import is_appointment_event
        from .silence_revisit import SILENCE_REVISIT_EVENT

        event = await self.ledger.get_by_occurrence_id(occurrence_id)
        if event is None:
            raise RuntimeError("PersonalOpportunityOccurrenceMissing")
        if event.event_type == SILENCE_REVISIT_EVENT and self.revisit is not None:
            await self.revisit.record_seen(occurrence_id, stream_id=stream_id)
        elif self.is_care_emergence(event) and (
            stream_id and await self._care_route(event) == stream_id
        ):
            await self._record_seen(event, target="chatter")
        elif is_appointment_event(event, target="chatter") and event.metadata.get("target_stream_id") == stream_id:
            await self._record_seen(event, target="chatter")
        else:
            raise RuntimeError("PersonalOpportunityDeliveryTargetMismatch")
        self._queued_until.pop(occurrence_id, None)

    @staticmethod
    def is_care_emergence(event: LifeEvent) -> bool:
        from .care_pool import is_care_emergence

        return is_care_emergence(event)

    async def heartbeat_current(self, event: LifeEvent) -> bool:
        from ..opportunity.appointments import is_appointment_event
        from .care_pool import is_care_capacity_review

        if is_appointment_event(event, target="heartbeat"):
            return not await self._has_seen(event) and await self.appointments.is_current(event)
        if is_care_capacity_review(event):
            return not await self._has_seen(event) and await self.care.current_capacity_review(event)
        if self.is_care_emergence(event):
            return (
                not await self._care_route(event)
                and not await self._has_seen(event)
                and await self.care.current_emergence(
                    event, await self.latest_inbound(), first_delivery=True,
                )
            )
        return False

    def heartbeat_opportunities(self, events: tuple[LifeEvent, ...]) -> tuple[LifeEvent, ...]:
        from ..opportunity.appointments import is_appointment_event
        from .care_pool import is_care_capacity_review

        return tuple(
            event for event in events
            if (
                is_appointment_event(event, target="heartbeat")
                or self.is_care_emergence(event)
                or is_care_capacity_review(event)
            )
        )

    def heartbeat_receipt_writes(
        self, events: tuple[LifeEvent, ...],
    ) -> tuple[dict[str, Any], ...]:
        return tuple(
            write
            for event in self.heartbeat_opportunities(events)
            for write in self._receipt_writes(event, target="heartbeat")
        )

    async def require_current_heartbeat(self, events: tuple[LifeEvent, ...]) -> None:
        for event in events:
            if not await self.heartbeat_current(event):
                raise PersonalOpportunityInputChanged(event.event_type)

    async def render_care_suffix(self, emergence: LifeEvent | None = None) -> str:
        if emergence is not None:
            if not await self.care.current_emergence(emergence, await self.latest_inbound()):
                emergence = None
        return await self.care.render_suffix(emergence=emergence)
