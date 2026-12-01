"""Collect due opportunity facts. Producers never write cooldown on collect."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from src.app.plugin_system.api import log_api

from .contracts import OpportunityOffer
from .render import clip_utf8

logger = log_api.get_logger("life_engine.opportunity")

CommitHook = Callable[[Any], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class CollectedOffer:
    offer: OpportunityOffer
    commit: CommitHook | None = None


def _now() -> datetime:
    return datetime.now(UTC).astimezone()


def _now_iso(now: datetime | None = None) -> str:
    return (now or _now()).isoformat()


def _config(service: Any, override: Any | None = None) -> Any | None:
    if override is not None:
        return override
    cfg_fn = getattr(service, "_cfg", None)
    if callable(cfg_fn):
        return cfg_fn()
    plugin = getattr(service, "plugin", None)
    return getattr(plugin, "config", None)


async def collect_file_care_invitation(
    service: Any,
    *,
    now: datetime | None = None,
) -> CollectedOffer | None:
    from ..prompts.sections import (
        _FILE_CARE_COOLDOWN_HOURS,
        _read_file_care_invited_at,
        _write_file_care_invited_at,
        inspect_handwritten_diary_clutter,
    )

    workspace_fn = getattr(service, "_workspace_dir", None)
    if workspace_fn is None:
        return None
    try:
        workspace = workspace_fn()
    except Exception:  # noqa: BLE001
        return None
    moment = now or _now()
    last_invited = _read_file_care_invited_at(workspace)
    if last_invited is not None:
        elapsed = (moment - last_invited).total_seconds() / 3600.0
        if elapsed < _FILE_CARE_COOLDOWN_HOURS:
            return None
    census = inspect_handwritten_diary_clutter(workspace / "diaries")
    if census is None:
        return None
    observed_at = _now_iso(moment)

    async def commit(_receipt: Any) -> bool:
        try:
            _write_file_care_invited_at(workspace, moment)
        except OSError:
            logger.debug("file care cooldown state could not be written")
            return False
        return True

    return CollectedOffer(
        OpportunityOffer(
            offer_id="file_care:diaries",
            kind="invitation",
            domain="file_care",
            producer="file_care_census",
            observed_at=observed_at,
            facts=dict(census),
            disclosure_ref=("nucleus_list_files", "read"),
        ),
        commit=commit,
    )


async def collect_epistemic_invitation(
    service: Any,
    *,
    config: Any | None = None,
) -> CollectedOffer | None:
    cfg = _config(service, config)
    curiosity_cfg = getattr(cfg, "curiosity", None) if cfg is not None else None
    enabled = curiosity_cfg is None or (
        bool(getattr(curiosity_cfg, "enabled", True))
        and bool(getattr(curiosity_cfg, "inject_to_heartbeat", True))
    )
    if not enabled:
        return None
    engine_fn = getattr(service, "_get_curiosity_engine", None)
    if not callable(engine_fn):
        return None
    try:
        opportunity = await engine_fn().load_opportunity()
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "epistemic opportunity unavailable: "
            f"error_type={type(exc).__name__}"
        )
        return None
    if opportunity is None:
        return None
    observed_at = _now_iso()
    return CollectedOffer(
        OpportunityOffer(
            offer_id=f"epistemic:{opportunity.opportunity_id}",
            kind="invitation",
            domain="epistemic",
            producer="curiosity_engine",
            observed_at=observed_at,
            facts={
                "opportunity_id": opportunity.opportunity_id,
                "source_occurrence_id": opportunity.source_occurrence_id,
                "observed_gap": clip_utf8(opportunity.observed_gap, 200),
                "open_question": clip_utf8(opportunity.open_question, 200),
                "possible_next_look": clip_utf8(opportunity.possible_next_look, 200),
                "generator_note": clip_utf8(opportunity.generator_note, 200),
            },
            disclosure_ref=("nucleus_search_memory", "recall_context"),
        )
    )


async def collect_all_offers(
    service: Any,
    *,
    config: Any | None = None,
    now: datetime | None = None,
) -> tuple[list[CollectedOffer], tuple[str, ...]]:
    """Collect every producer; isolate failures as error_type names only."""

    collected: list[CollectedOffer] = []
    errors: list[str] = []

    async def _run(
        name: str, factory: Callable[[], Awaitable[CollectedOffer | None]]
    ) -> None:
        try:
            result = await factory()
        except Exception as exc:  # noqa: BLE001
            errors.append(type(exc).__name__)
            logger.debug(
                f"opportunity producer failed: producer={name} "
                f"error_type={type(exc).__name__}"
            )
            return
        if result is not None:
            collected.append(result)

    await _run("file_care", lambda: collect_file_care_invitation(service, now=now))
    await _run(
        "epistemic",
        lambda: collect_epistemic_invitation(service, config=config),
    )
    return collected, tuple(dict.fromkeys(errors))
