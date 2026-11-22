"""One bounded subject care pool and the quiet-time emergence reservation."""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

from ..storage.event_adapters import SQLLifeEventStore, _is_chat_global_inbound
from ..storage.event_contracts import LifeEventOccurrenceConflict
from ..storage.runtime_adapters import SQLRuntimeStateStore
from ..storage.runtime_contracts import RuntimeStateConflict, RuntimeStateCorrupt
from .event_bus import LifeEvent, LifeEventChannel, LifeEventPriority
from .personal_opportunities import DELIVERY_NAMESPACE

CARE_EMERGENCE_EVENT = "chat.care_emergence.available"
CARE_CAPACITY_REVIEW_EVENT = "chat.care_capacity_review.available"
CARE_EMERGENCE_SOURCE = "infrastructure:chat-global-care-pool"
CARE_POOL_SUFFIX_OPEN = "<care-point-pool>"
CARE_POOL_SUFFIX_CLOSE = "</care-point-pool>"
CARE_POOL_MUTATION_EVENT = "care_pool.item_changed"
CARE_POOL_RENEWAL_EVENT = "care_pool.item_renewed"

_NAMESPACE = "life_engine.care_pool"
_STATE_KEY = "chat_global"
_SCHEMA = 1
_RETRIES = 8
_ITEM_ID = re.compile(r"care_[0-9a-f]{32}")
_ITEM_HISTORY_PREFIX = "care-pool:item:"


class CarePoolOperationConflict(RuntimeError):
    """The same tool-call identity was bound to another mutation."""


class CarePoolCapacityReviewQueueFull(CarePoolOperationConflict):
    """Accept another candidate after deciding on a waiting one."""


class CarePoolCapacityDecisionRequiresReason(ValueError):
    """A capacity choice must include the actor's reason."""


class CareItemUnavailable(LookupError):
    """The requested item is absent from the relevant visible or archived state."""


class CareItemVersionConflict(RuntimeError):
    """The requested item version has changed since the decision."""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _prompt_json(value: Any) -> str:
    return _json(value).replace("<", r"\u003c").replace(">", r"\u003e")


def _text(value: str, *, maximum: int, required: bool = False) -> str:
    if not isinstance(value, str) or len(value.encode()) > maximum:
        raise ValueError("CarePoolTextOutsideBudget")
    if required and not value.strip():
        raise ValueError("CarePoolTextRequired")
    return value


def _time(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("CarePoolTimezoneRequired")
    return at.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class _Item:
    item_id: str
    version: int
    content: str
    reason: str
    source_ref: str
    result: str
    actor: str
    changed_at: str

    def view(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "version": self.version,
            "content": self.content,
            "reason": self.reason,
            "source_ref": self.source_ref,
            "result": self.result,
        }


@dataclass(frozen=True, slots=True)
class _QuietInterval:
    inbound_id: str
    inbound_position: int
    due_at: str
    selection: _Item | None = None


@dataclass(frozen=True, slots=True)
class _Renewal:
    item_id: str
    origin_id: str
    due_at: str

    @property
    def emergence_id(self) -> str:
        return f"chat:care-emergence:renewed:{_digest(self.origin_id)}"

    def emergence(self) -> LifeEvent:
        return LifeEvent(
            event_id=self.emergence_id,
            occurrence_id=self.emergence_id,
            sequence=0,
            timestamp=self.due_at,
            source=CARE_EMERGENCE_SOURCE,
            source_instance_id=CARE_EMERGENCE_SOURCE,
            channel=LifeEventChannel.PROACTIVE.value,
            event_type=CARE_EMERGENCE_EVENT,
            priority=int(LifeEventPriority.LOW),
            salience=0.0,
            causation_id=self.origin_id,
            content=(
                "你明确续约的在意点再次浮现。"
                f"在末尾在意点池里查看 {self.item_id} 的当前内容和已有处理结果。"
            ),
            metadata={"care_item_id": self.item_id, "renewed": True},
        )


@dataclass(frozen=True, slots=True)
class _State:
    revision: int
    items: tuple[_Item, ...]
    quiet: _QuietInterval | None
    renewals: tuple[_Renewal, ...] = ()
    pending: tuple[_Item, ...] = ()

    def payload(self) -> dict[str, Any]:
        return {
            "items": [asdict(item) for item in self.items],
            "quiet": asdict(self.quiet) if self.quiet else None,
            "renewals": [asdict(renewal) for renewal in self.renewals],
            "pending": [asdict(item) for item in self.pending],
        }


@dataclass(frozen=True, slots=True)
class _Change:
    item: _Item
    previous: _Item | None
    items: tuple[_Item, ...]
    pending: tuple[_Item, ...]
    promoted: tuple[_Item, ...]


def is_care_capacity_review(event: LifeEvent) -> bool:
    """Recognize a capacity decision request from the pool scheduler."""
    return (
        event.event_type == CARE_CAPACITY_REVIEW_EVENT
        and event.source == CARE_EMERGENCE_SOURCE
        and event.source_instance_id == CARE_EMERGENCE_SOURCE
        and event.channel == LifeEventChannel.PROACTIVE.value
    )


def is_care_emergence(event: LifeEvent) -> bool:
    """Recognize the internal opportunity's producer and channel."""

    return (
        event.event_type == CARE_EMERGENCE_EVENT
        and event.source == CARE_EMERGENCE_SOURCE
        and event.source_instance_id == CARE_EMERGENCE_SOURCE
        and event.channel == LifeEventChannel.PROACTIVE.value
    )


def _is_inbound(inbound: LifeEvent | None) -> bool:
    return bool(
        inbound is not None
        and _is_chat_global_inbound(inbound)
        and inbound.occurrence_id
        and inbound.recorded_at
        and inbound.sequence > 0
    )


class CarePool:
    """Use selected SQL authority for current state and immutable tool decisions."""

    def __init__(
        self,
        store: SQLRuntimeStateStore,
        *,
        event_store: SQLLifeEventStore,
        capacity: int = 5,
        quiet_min_minutes: int = 30,
        quiet_max_minutes: int = 60,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sample_minutes: Callable[[int, int], int] = random.randint,
        pick: Callable[[Sequence[_Item]], _Item] = random.choice,
    ) -> None:
        if store.runtime is not event_store.runtime:
            raise ValueError("CarePoolRequiresOneStorageAuthority")
        if not 1 <= capacity <= 64:
            raise ValueError("CarePoolCapacityOutOfRange")
        if not 1 <= quiet_min_minutes <= quiet_max_minutes:
            raise ValueError("CarePoolQuietIntervalOutOfRange")
        self._store = store
        self._events = event_store
        self._capacity = capacity
        self._quiet_min = quiet_min_minutes
        self._quiet_max = quiet_max_minutes
        self._now = now
        self._sample_minutes = sample_minutes
        self._pick = pick

    async def _load(self) -> _State:
        record = await self._store.get_state(_NAMESPACE, _STATE_KEY)
        if record is None:
            return _State(0, (), None)
        if record.schema_version != _SCHEMA:
            raise RuntimeStateCorrupt("CarePoolStateSchemaUnsupported")
        try:
            items = tuple(_Item(**item) for item in record.payload["items"])
            raw_quiet = record.payload["quiet"]
            quiet = None
            if raw_quiet is not None:
                quiet = dict(raw_quiet)
                selection = quiet["selection"]
                quiet["selection"] = _Item(**selection) if selection else None
                quiet = _QuietInterval(**quiet)
            renewals = tuple(_Renewal(**item) for item in record.payload.get("renewals", []))
            pending = tuple(_Item(**item) for item in record.payload.get("pending", []))
            return _State(record.revision, items, quiet, renewals, pending)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeStateCorrupt("CarePoolStateInvalid") from exc

    def _admit(
        self, items: tuple[_Item, ...], pending: tuple[_Item, ...],
    ) -> tuple[tuple[_Item, ...], tuple[_Item, ...], tuple[_Item, ...]]:
        free_slots = max(0, self._capacity - len(items))
        promoted = pending[:free_slots]
        return (*items, *promoted), pending[free_slots:], promoted

    def _capacity_event(self, state: _State) -> LifeEvent | None:
        if len(state.items) < self._capacity or (
            len(state.items) == self._capacity and not state.pending
        ):
            return None
        candidate = state.pending[0] if state.pending else None
        if candidate is not None and len(state.items) == self._capacity:
            identity = [self._capacity, candidate.item_id, candidate.version]
            occurred_at = candidate.changed_at
        else:
            # A capacity decrease can leave several retained items over the
            # new limit. The next explicit removal may require another review.
            identity = [self._capacity, [(item.item_id, item.version) for item in state.items]]
            occurred_at = max(item.changed_at for item in state.items)
        occurrence = f"care-pool:capacity-review:{_digest(_json(identity))}"
        return LifeEvent(
            event_id=occurrence,
            occurrence_id=occurrence,
            sequence=0,
            timestamp=occurred_at,
            source=CARE_EMERGENCE_SOURCE,
            source_instance_id=CARE_EMERGENCE_SOURCE,
            channel=LifeEventChannel.PROACTIVE.value,
            event_type=CARE_CAPACITY_REVIEW_EVENT,
            priority=int(LifeEventPriority.NORMAL),
            content=(
                "在意点池需要一次容量选择。请查看末尾在意点池内已保留的条目和当前候选，"
                "明确选择一条放下。用 nucleus_care_pool 的 remove 提交选中条目的 ID、"
                "它当前的版本和你选择的理由。未作选择时会保留这些条目。"
            ),
        )

    async def capacity_review(self) -> LifeEvent | None:
        """Return the unresolved review, filling available slots after a capacity increase."""
        for _ in range(_RETRIES):
            state = await self._load()
            items, pending, promoted = self._admit(state.items, state.pending)
            if not promoted:
                return self._capacity_event(state)
            state = replace(state, items=items, pending=pending)
            try:
                await self._store.put_state(**self._state_write(state))
            except RuntimeStateConflict:
                continue
            return self._capacity_event(state)
        raise RuntimeStateConflict("CarePoolCapacityReviewConflict")

    async def current_capacity_review(self, event: LifeEvent) -> bool:
        current = self._capacity_event(await self._load())
        return bool(
            is_care_capacity_review(event)
            and current is not None
            and event.occurrence_id == current.occurrence_id
            and event.content == current.content
        )

    def _pool_view(self, state: _State) -> dict[str, Any]:
        view: dict[str, Any] = {
            "capacity": self._capacity,
            "items": [item.view() for item in state.items],
        }
        if (review := self._capacity_event(state)) is not None:
            view["capacity_review"] = {
                "review_id": review.occurrence_id,
                "candidate": (
                    state.pending[0].view()
                    if state.pending and len(state.items) == self._capacity else None
                ),
                "pending_count": len(state.pending),
            }
        return view

    @staticmethod
    def _state_write(state: _State) -> dict[str, Any]:
        return {
            "namespace": _NAMESPACE,
            "state_key": _STATE_KEY,
            "expected_revision": state.revision,
            "schema_version": _SCHEMA,
            "payload": state.payload(),
        }

    async def _last_appended_item(self, item_id: str) -> _Item | None:
        """Retrieve the latest subject-authored version even after it left the view."""

        prefix = f"{_ITEM_HISTORY_PREFIX}{item_id}"
        async with self._events.runtime.unit_of_work() as uow:
            value = (
                (
                    await uow.session.execute(
                        text(
                            """SELECT ingest_position, occurrence_id, source_sequence,
                            recorded_at, payload_json
                        FROM raw_life_events
                        WHERE source_event_id >= :start AND source_event_id < :end
                        ORDER BY ingest_position DESC LIMIT 1"""
                        ),
                        {"start": f"{prefix}:", "end": f"{prefix};"},
                    )
                )
                .mappings()
                .first()
            )
        if value is None:
            return None
        event = self._events._decode_event(value)
        if event.event_type != CARE_POOL_MUTATION_EVENT:
            raise RuntimeStateCorrupt("CarePoolHistoryEventInvalid")
        return _Item(**event.metadata["after"])

    @staticmethod
    def _replay(
        prior: LifeEvent, fingerprint: str, *, kind: str = CARE_POOL_MUTATION_EVENT,
    ) -> dict[str, Any]:
        if (
            prior.event_type != kind
            or prior.metadata.get("operation_sha256") != fingerprint
        ):
            raise CarePoolOperationConflict("CarePoolOperationPayloadChanged")
        receipt = {**prior.metadata["receipt"], "idempotent_replay": True}
        if kind == CARE_POOL_RENEWAL_EVENT:
            receipt["action"] = "keep"
        return receipt

    async def _commit_change(self, state: _State, event: LifeEvent) -> None:
        stage = self._store._state_write(**self._state_write(state))

        async def commit(session: Any) -> None:
            recorded = await self._events._database_now(session)
            await self._events._append_one(session, event, database_now=recorded)
            await stage(session)

        await self._events._write(commit)

    async def manage(
        self,
        *,
        actor: str,
        operation_id: str = "",
        source_occurrence_id: str = "",
        source_instance_id: str = "",
        tool_call_id: str = "",
        action: str,
        item_id: str = "",
        content: str | None = None,
        reason: str | None = None,
        source_ref: str | None = None,
        result: str | None = None,
        expected_version: int = 0,
    ) -> dict[str, Any]:
        """Apply a subject operation once, preserving its old and new versions."""

        _text(actor, maximum=512, required=True)
        if action == "list":
            return self._pool_view(await self._load())
        if action not in {"add", "update", "remove", "reintroduce"}:
            raise ValueError("CarePoolActionUnknown")
        _text(operation_id, maximum=512, required=True)
        _text(source_occurrence_id, maximum=512, required=True)
        _text(source_instance_id, maximum=512, required=True)
        _text(tool_call_id, maximum=512)
        if action == "add":
            if item_id or expected_version != 0:
                raise ValueError("CarePoolAddDoesNotTakeExistingItem")
            _text(content if content is not None else "", maximum=512, required=True)
            _text(reason if reason is not None else "", maximum=512, required=True)
            item_id = f"care_{_digest(operation_id)[:32]}"
        if not _ITEM_ID.fullmatch(item_id):
            raise ValueError("CarePoolItemIdInvalid")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise TypeError("CarePoolVersionInvalid")
        if expected_version < 0 or (
            action in {"update", "remove"} and not expected_version
        ):
            raise ValueError("CarePoolVersionRequired")
        if action == "remove" and (content is not None or source_ref is not None):
            raise ValueError("CarePoolRemoveAcceptsReasonAndResult")
        updates = {
            field: _text(value, maximum=maximum, required=required)
            for field, value, maximum, required in (
                ("content", content, 512, True),
                ("reason", reason, 512, True),
                ("source_ref", source_ref, 512, False),
                ("result", result, 768, False),
            )
            if value is not None
        }
        if action == "update" and not updates:
            raise ValueError("CarePoolUpdateRequiresChange")
        operation = _digest(operation_id)
        occurrence = f"care-pool:mutation:{operation}"
        fingerprint = _digest(
            _json(
                {
                    "actor": actor,
                    "source_occurrence_id": source_occurrence_id,
                    "source_instance_id": source_instance_id,
                    "tool_call_id": tool_call_id,
                    "action": action,
                    "item_id": item_id,
                    "expected_version": expected_version,
                    "fields": updates,
                }
            )
        )
        at = self._now().astimezone(UTC).isoformat()
        for _ in range(_RETRIES):
            if (
                prior := await self._events.get_by_occurrence_id(occurrence)
            ) is not None:
                return self._replay(prior, fingerprint)
            state = await self._load()
            if (
                action == "remove" and "reason" not in updates
                and self._capacity_event(state) is not None
            ):
                raise CarePoolCapacityDecisionRequiresReason("CarePoolCapacityDecisionRequiresReason")
            try:
                change = await self._change(
                    state,
                    action=action,
                    item_id=item_id,
                    actor=actor,
                    at=at,
                    updates=updates,
                    expected_version=expected_version,
                )
            except (CareItemUnavailable, CareItemVersionConflict):
                # A concurrent identical write may have changed the item after
                # the first receipt lookup but before this snapshot was read.
                prior = await self._events.get_by_occurrence_id(occurrence)
                if prior is not None:
                    return self._replay(prior, fingerprint)
                raise
            receipt: dict[str, Any] = {
                "action": action,
                "item": change.item.view(),
                "evicted_item_ids": [],
                "mutation_occurrence_id": occurrence,
            }
            if change.item in change.pending:
                receipt["status"] = "pending_capacity_review"
            if change.promoted:
                receipt["promoted_item_ids"] = [item.item_id for item in change.promoted]
            event = LifeEvent(
                event_id=f"{_ITEM_HISTORY_PREFIX}{item_id}:{operation}",
                occurrence_id=occurrence,
                sequence=0,
                timestamp=at,
                source="life_engine.care_pool",
                channel=LifeEventChannel.LIFE.value,
                event_type=CARE_POOL_MUTATION_EVENT,
                source_instance_id=source_instance_id,
                causation_id=source_occurrence_id,
                content=_json(change.item.view()),
                metadata={
                    "actor_consciousness_instance_id": actor,
                    "tool_call_id": tool_call_id,
                    "operation_sha256": fingerprint,
                    "receipt": receipt,
                    "before": asdict(change.previous) if change.previous else None,
                    "after": asdict(change.item),
                },
            )
            try:
                visible_ids = {item.item_id for item in change.items}
                renewals = tuple(r for r in state.renewals if r.item_id in visible_ids)
                await self._commit_change(
                    replace(state, items=change.items, renewals=renewals, pending=change.pending),
                    event,
                )
            except (RuntimeStateConflict, LifeEventOccurrenceConflict):
                continue
            return {**receipt, "idempotent_replay": False}
        raise RuntimeStateConflict("CarePoolMutationConflict")

    async def _delivery(self, emergence_id: str) -> str | None:
        record = await self._store.get_state(DELIVERY_NAMESPACE, _digest(emergence_id))
        return record.updated_at if record is not None else None

    async def renew(
        self,
        *,
        actor: str,
        operation_id: str,
        source_occurrence_id: str,
        source_instance_id: str,
        tool_call_id: str,
        item_id: str,
        emergence_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """Schedule one additional emergence after a published opportunity."""

        for value in (actor, operation_id, source_occurrence_id, source_instance_id, emergence_id, reason):
            _text(value, maximum=512, required=True)
        _text(tool_call_id, maximum=512)
        if not _ITEM_ID.fullmatch(item_id):
            raise ValueError("CarePoolItemIdInvalid")

        occurrence = f"care-pool:renewal:{_digest(emergence_id)}"
        fingerprint = _digest(_json({
            "actor": actor,
            "operation": operation_id,
            "source": source_occurrence_id,
            "instance": source_instance_id,
            "tool_call": tool_call_id,
            "item": item_id,
            "emergence": emergence_id,
            "reason": reason,
        }))
        origin = await self._events.get_by_occurrence_id(emergence_id)
        if origin is None or not is_care_emergence(origin) or origin.metadata.get("care_item_id") != item_id:
            raise CareItemUnavailable("CarePoolEmergenceUnavailable")
        now = self._now().astimezone(UTC)
        renewal: _Renewal | None = None
        for _ in range(_RETRIES):
            if (prior := await self._events.get_by_occurrence_id(occurrence)) is not None:
                return self._replay(prior, fingerprint, kind=CARE_POOL_RENEWAL_EVENT)
            state = await self._load()
            if not any(item.item_id == item_id for item in state.items):
                raise CareItemUnavailable("CareItemUnavailable")

            active: list[_Renewal] = []
            for existing in state.renewals:
                if existing.item_id != item_id:
                    active.append(existing)
                elif existing.origin_id == emergence_id:
                    prior = await self._events.get_by_occurrence_id(occurrence)
                    if prior is None:
                        raise RuntimeStateCorrupt("CarePoolRenewalReceiptMissing")
                    return self._replay(prior, fingerprint, kind=CARE_POOL_RENEWAL_EVENT)
                elif not await self._delivery(existing.emergence_id):
                    if existing.emergence_id != emergence_id:
                        raise CarePoolOperationConflict("CarePoolItemAlreadyRenewed")
                    # Preserve the current occurrence until its heartbeat commits.
                    active.append(existing)
            if not (
                self._matches_emergence(origin, state, allow_updated_item=True)
                or await self._delivery(emergence_id)
            ):
                raise CareItemUnavailable("CarePoolEmergenceUnavailable")

            if renewal is None:
                delay = self._sample_minutes(self._quiet_min, self._quiet_max)
                renewal = _Renewal(item_id, emergence_id, (now + timedelta(minutes=delay)).isoformat())
            receipt = {
                "action": "keep",
                "item_id": item_id,
                "emergence_id": emergence_id,
                "next_due_at": renewal.due_at,
                "mutation_occurrence_id": occurrence,
            }
            event = LifeEvent(
                event_id=occurrence,
                occurrence_id=occurrence,
                sequence=0,
                timestamp=now.isoformat(),
                source="life_engine.care_pool",
                channel=LifeEventChannel.LIFE.value,
                event_type=CARE_POOL_RENEWAL_EVENT,
                source_instance_id=source_instance_id,
                correlation_id=source_occurrence_id,
                causation_id=emergence_id,
                content=reason,
                metadata={
                    "actor_consciousness_instance_id": actor,
                    "tool_call_id": tool_call_id,
                    "operation_sha256": fingerprint,
                    "receipt": receipt,
                },
            )
            try:
                await self._commit_change(replace(state, renewals=(*active, renewal)), event)
            except (RuntimeStateConflict, LifeEventOccurrenceConflict):
                continue
            return {**receipt, "idempotent_replay": False}
        raise RuntimeStateConflict("CarePoolMutationConflict")

    async def _change(
        self,
        state: _State,
        *,
        action: str,
        item_id: str,
        actor: str,
        at: str,
        updates: dict[str, str],
        expected_version: int,
    ) -> _Change:
        items = state.items
        pending = state.pending
        previous = next(
            (item for item in (*items, *pending) if item.item_id == item_id), None,
        )
        if action == "add":
            item = _Item(
                item_id,
                1,
                updates["content"],
                updates["reason"],
                updates.get("source_ref", ""),
                updates.get("result", ""),
                actor,
                at,
            )
        else:
            if action == "reintroduce":
                if previous is not None:
                    raise CareItemVersionConflict("CareItemAlreadyVisible")
                previous = await self._last_appended_item(item_id)
            if previous is None:
                raise CareItemUnavailable("CareItemUnavailable")
            if expected_version and previous.version != expected_version:
                raise CareItemVersionConflict("CareItemVersionChanged")
            item = replace(
                previous,
                version=previous.version + 1,
                actor=actor,
                changed_at=at,
                **updates,
            )
        if action == "update":
            items = tuple(item if old.item_id == item_id else old for old in items)
            pending = tuple(item if old.item_id == item_id else old for old in pending)
        elif action == "remove":
            items = tuple(old for old in items if old.item_id != item_id)
            pending = tuple(old for old in pending if old.item_id != item_id)
        else:
            pending = (*pending, item)
        items, pending, promoted = self._admit(items, pending)
        if action in {"add", "reintroduce"} and len(pending) > self._capacity:
            raise CarePoolCapacityReviewQueueFull("CarePoolCapacityReviewQueueFull")
        return _Change(item, previous, items, pending, tuple(
            admitted for admitted in promoted if admitted.item_id != item_id
        ))

    def _emergence(
        self, state: _State, *, allow_updated_item: bool = False,
    ) -> LifeEvent | None:
        quiet = state.quiet
        if quiet is None or quiet.selection is None:
            return None
        chosen = quiet.selection
        if not any(
            item.item_id == chosen.item_id
            and (allow_updated_item or item.version == chosen.version)
            for item in state.items
        ):
            return None
        event_id = f"chat:care-emergence:{_digest(quiet.inbound_id)}"
        return LifeEvent(
            event_id=event_id,
            occurrence_id=event_id,
            sequence=0,
            timestamp=quiet.due_at,
            source=CARE_EMERGENCE_SOURCE,
            source_instance_id=CARE_EMERGENCE_SOURCE,
            channel=LifeEventChannel.PROACTIVE.value,
            event_type=CARE_EMERGENCE_EVENT,
            priority=int(LifeEventPriority.LOW),
            salience=0.0,
            causation_id=quiet.inbound_id,
            content="安静时浮现的在意点。" + _prompt_json(chosen.view()),
            metadata={
                "care_item_id": chosen.item_id,
                "care_item_version": chosen.version,
                "source_ref": chosen.source_ref,
            },
        )

    async def reserve_emergence(self, inbound: LifeEvent | None) -> LifeEvent | None:
        """Sample a threshold and reserve at most one stable occurrence per inbound."""

        if inbound is None or not _is_inbound(inbound):
            return None
        sampled_due: str | None = None
        proposed: _Item | None = None
        for _ in range(_RETRIES):
            state = await self._load()
            quiet = state.quiet
            renewals = state.renewals
            if quiet is not None and quiet.inbound_position > inbound.sequence:
                return None
            if quiet is None or quiet.inbound_id != inbound.occurrence_id:
                if sampled_due is None:
                    threshold = self._sample_minutes(self._quiet_min, self._quiet_max)
                    sampled_due = (
                        _time(inbound.recorded_at) + timedelta(minutes=threshold)
                    ).isoformat()
                quiet = _QuietInterval(
                    inbound.occurrence_id, inbound.sequence, sampled_due
                )
                # Finished renewals stay out of the natural draw until a new
                # genuine message starts a different quiet interval.
                arrivals = _time(inbound.recorded_at)
                pending = []
                for renewal in renewals:
                    delivered_at = await self._delivery(renewal.emergence_id)
                    if delivered_at is None or _time(delivered_at) >= arrivals:
                        pending.append(renewal)
                renewals = tuple(pending)
            renewed_items = {renewal.item_id for renewal in renewals}
            visible = tuple(item for item in state.items if item.item_id not in renewed_items)
            if (
                quiet.selection is None
                and visible
                and self._now() >= _time(quiet.due_at)
            ):
                if proposed not in visible:
                    proposed = self._pick(visible)
                quiet = replace(quiet, selection=proposed)
            if quiet == state.quiet:
                return self._emergence(state)
            selected = replace(state, quiet=quiet, renewals=renewals)
            try:
                await self._store.put_state(**self._state_write(selected))
            except RuntimeStateConflict:
                continue
            return self._emergence(selected)
        raise RuntimeStateConflict("CarePoolEmergenceConflict")

    async def due_renewals(self, inbound: LifeEvent) -> tuple[LifeEvent, ...]:
        """Return stable next appearances whose origin was delivered and quiet time elapsed."""
        state = await self._load()
        quiet = state.quiet
        now = self._now()
        if quiet is None or quiet.inbound_id != inbound.occurrence_id or now < _time(quiet.due_at):
            return ()
        visible_ids = {item.item_id for item in state.items}
        # If the natural origin can still be delivered, let its heartbeat
        # finish first. A superseding inbound may make that old origin
        # permanently ineligible, but it does not erase an explicit renewal.
        active_origins = {renewal.emergence_id for renewal in state.renewals}
        natural = self._emergence(state)
        if natural is not None:
            active_origins.add(natural.occurrence_id)
        events = [
            renewal.emergence() for renewal in state.renewals
            if renewal.item_id in visible_ids
            and now >= _time(renewal.due_at)
            and (renewal.origin_id not in active_origins or await self._delivery(renewal.origin_id))
            and not await self._delivery(renewal.emergence_id)
        ]
        return tuple(events)

    @staticmethod
    def _same_emergence(event: LifeEvent, expected: LifeEvent | None) -> bool:
        return bool(
            expected is not None
            and is_care_emergence(event)
            and event.occurrence_id == expected.occurrence_id
            and event.causation_id == expected.causation_id
            and event.metadata == expected.metadata
            and event.content == expected.content
        )

    def _matches_emergence(
        self, event: LifeEvent, state: _State, *, allow_updated_item: bool = False,
    ) -> bool:
        if not event.metadata.get("renewed"):
            return self._same_emergence(
                event, self._emergence(state, allow_updated_item=allow_updated_item),
            )
        if not any(item.item_id == event.metadata.get("care_item_id") for item in state.items):
            return False
        return any(
            self._same_emergence(event, renewal.emergence()) for renewal in state.renewals
            if renewal.emergence_id == event.occurrence_id
        )

    async def current_emergence(
        self,
        event: LifeEvent,
        inbound: LifeEvent | None,
    ) -> bool:
        """Check current true inbound generation and exact selected visible version."""

        if not event.metadata.get("renewed") and (
            not _is_inbound(inbound) or event.causation_id != inbound.occurrence_id
        ):
            return False
        return self._matches_emergence(event, await self._load())

    async def render_suffix(self, emergence: LifeEvent | None = None) -> str:
        """Return only the current request suffix, using the same view for both Sessions."""

        state = await self._load()
        selected = (
            emergence.metadata["care_item_id"]
            if emergence is not None
            and self._matches_emergence(emergence, state)
            else None
        )
        view = {**self._pool_view(state), "emerged_item_id": selected}
        if selected is not None:
            view["emergence_id"] = emergence.occurrence_id
        return (
            f"{CARE_POOL_SUFFIX_OPEN}\n{_prompt_json(view)}\n{CARE_POOL_SUFFIX_CLOSE}"
        )
