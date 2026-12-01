"""Route due personal opportunities through the existing two agent loops."""

from __future__ import annotations

import hashlib
import time
from typing import Any

from src.kernel.llm.context_delivery import EffectiveContextReceipt
from src.kernel.logger import get_logger

from ..storage.runtime_contracts import RuntimeStateConflict
from .event_bus import LifeEvent
from .heartbeat_inbox import HeartbeatRawPage
from .heartbeat_workers import HeartbeatWorkers, is_worker_result
from .plan_pool import PlanPool, is_plan_event
from .session_mailbox import (
    SESSION_MAIL_CHATTER_STREAM_ID,
    SESSION_MAIL_KIND,
    SessionMailbox,
    is_session_mail,
)

DELIVERY_NAMESPACE = "life.personal_opportunity.delivery"
_CARE_ROUTE_NAMESPACE = "life.personal_opportunity.care_route"
CARE_EMERGENCE_KIND = "care_emergence"
WAKE_RETRY_SECONDS = 120.0


class PersonalOpportunityInputChanged(RuntimeError):
    """The selected opportunity changed before its first model attempt."""


class PersonalOpportunities:
    """Shared scheduler binding; repositories own the meaning of each due fact."""

    workers: HeartbeatWorkers | None = None
    plans: PlanPool | None = None
    mailbox: SessionMailbox | None = None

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
        if getattr(config, "session_mail_enabled", False):
            self.mailbox = SessionMailbox(self.ledger, self.state, wake=self._wake_session_mail)
        if getattr(config, "plans_enabled", False):
            self.plans = PlanPool(service)
        if getattr(getattr(service._cfg(), "worker", None), "enabled", False):
            self.workers = HeartbeatWorkers(service)
        if self.mailbox is not None or self.plans is not None:
            get_logger("life_engine").info(
                "主动机会扩展已接入: "
                f"session_mail_enabled={self.mailbox is not None} "
                f"plans_enabled={self.plans is not None}"
            )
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
        producers = [self._poll_existing]
        if self.mailbox is not None:
            producers.append(self._poll_session_mail)
        if self.workers is not None and not self.workers.drained:
            producers.append(self.workers.poll)
        if self.plans is not None:
            producers.append(self.plans.poll)
        failures = []
        for poll in producers:
            try:
                await poll()
            except Exception as error:  # Report after every producer has had its turn.
                failures.append(error)
        if len(failures) > 1:
            raise ExceptionGroup("PersonalOpportunityPollFailed", failures)
        if failures:
            raise failures[0]

    async def _poll_existing(self) -> None:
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

    async def _poll_session_mail(self) -> None:
        mailbox = self.mailbox
        if mailbox is None:
            return
        for event in await mailbox.pending("heartbeat", limit=1):
            await self._wake_session_mail(event)
        for event in await mailbox.pending("chatter"):
            await self._wake_session_mail(event)

    async def _wake_session_mail(self, event: LifeEvent) -> None:
        """Route a durable internal message without finding a physical contact."""
        if is_session_mail(event, recipient="chatter"):
            await self._enqueue_chatter(event, SESSION_MAIL_KIND, SESSION_MAIL_CHATTER_STREAM_ID)
        elif is_session_mail(event, recipient="heartbeat"):
            now = time.monotonic()
            if self._queued_until.get(event.occurrence_id, 0.0) <= now:
                self.service._opportunity_wake_event.set()
                self._queued_until[event.occurrence_id] = now + WAKE_RETRY_SECONDS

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
        if stream_id == SESSION_MAIL_CHATTER_STREAM_ID:
            return self.mailbox is not None and is_session_mail(event, recipient="chatter") and (
                already_delivered or await self.mailbox.is_pending(event, "chatter")
            )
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

        if self.workers is not None and is_worker_result(event):
            return not await self._has_seen(event)
        if self.plans is not None and is_plan_event(event):
            return await self.plans.current(event)
        if self.mailbox is not None and is_session_mail(event, recipient="heartbeat"):
            return await self.mailbox.is_pending(event, "heartbeat")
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
                or (self.plans is not None and is_plan_event(event))
                or (self.workers is not None and is_worker_result(event))
                or (self.mailbox is not None and is_session_mail(event, recipient="heartbeat"))
                or self.is_care_emergence(event)
                or is_care_capacity_review(event)
            )
        )

    async def record_heartbeat_mail_seen(
        self,
        page: HeartbeatRawPage,
        *,
        wake_text: str,
        raw_receipt: EffectiveContextReceipt | None,
        final_request_id: str,
        final_attempt_id: str,
    ) -> None:
        """Acknowledge mail visibility independently of ordinary heartbeat completion."""
        if self.mailbox is None:
            return
        delivered_mail = tuple(
            event for event in page.events
            if is_session_mail(event, recipient="heartbeat")
        )
        if not delivered_mail:
            return
        if (
            raw_receipt is None
            or not page.matches_selected_content(wake_text)
            or not raw_receipt.exact_present
            or raw_receipt.delivery_id != page.delivery_id
            or raw_receipt.expected_utf8_bytes != page.delivery_bytes
            or raw_receipt.effective_utf8_bytes != page.delivery_bytes
            or raw_receipt.expected_sha256 != page.delivery_sha256
            or raw_receipt.effective_sha256 != page.delivery_sha256
            or any(event.occurrence_id in page.reference_only_ids for event in delivered_mail)
        ):
            raise ValueError("SessionMailDeliveryUnverified")
        for event in delivered_mail:
            await self.mailbox.record_seen(
                event,
                recipient="heartbeat",
                final_request_id=final_request_id,
                final_attempt_id=final_attempt_id,
                receipt=raw_receipt,
            )
            page.acknowledged_mail_ids.add(event.occurrence_id)

    def heartbeat_receipt_writes(
        self,
        events: tuple[LifeEvent, ...],
        *,
        raw_receipt: EffectiveContextReceipt | None = None,
        final_request_id: str = "",
        final_attempt_id: str = "",
        acknowledged_mail_ids: frozenset[str] = frozenset(),
    ) -> tuple[dict[str, Any], ...]:
        writes = []
        for event in self.heartbeat_opportunities(events):
            if self.plans is not None and is_plan_event(event):
                writes.append(self.plans.receipt_write(event))
            elif self.mailbox is not None and is_session_mail(event, recipient="heartbeat"):
                if event.occurrence_id in acknowledged_mail_ids:
                    continue
                if raw_receipt is None:
                    raise ValueError("SessionMailDeliveryUnverified")
                writes.append(self.mailbox.seen_write(
                    event,
                    recipient="heartbeat",
                    final_request_id=final_request_id,
                    final_attempt_id=final_attempt_id,
                    receipt=raw_receipt,
                ))
            else:
                writes.extend(self._receipt_writes(event, target="heartbeat"))
        return tuple(writes)

    async def pending_heartbeat_before_cursor(self, position: int) -> tuple[LifeEvent, ...]:
        """Recover pending addressed work that the ordinary raw cursor did not consume."""
        pending = list(await self.mailbox.pending("heartbeat", limit=4)) if self.mailbox else []
        if self.workers is not None:
            pending.extend(await self.workers.pending())
        if self.plans is not None:
            event = await self.plans.pending_goal()
            if event is not None:
                pending.append(event)
        return tuple([
            event for event in sorted(pending, key=lambda item: item.sequence)
            if 0 < event.sequence <= position and await self.heartbeat_current(event)
        ])

    async def require_current_heartbeat(self, events: tuple[LifeEvent, ...]) -> None:
        for event in events:
            if not await self.heartbeat_current(event):
                raise PersonalOpportunityInputChanged(event.event_type)

    async def render_care_suffix(self, emergence: LifeEvent | None = None) -> str:
        if emergence is not None:
            if not await self.care.current_emergence(emergence, await self.latest_inbound()):
                emergence = None
        return await self.care.render_suffix(emergence=emergence)
