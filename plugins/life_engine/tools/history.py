"""One read-only history declaration for the two authorized Sessions."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, ClassVar

from src.app.plugin_system.base import BaseTool
from src.kernel.logger import get_logger

from ..core.config import LifeEngineConfig
from ..initiative.reachability import load_reachable_surfaces
from ..opportunity.tool_context import _service_actor
from ..service.history_view import HistoryAccess, HistoryError, pack
from ..service.registry import get_life_engine_service
from ..service.session_history import SessionHistory
from ..service.session_mailbox import SESSION_MAIL_CHATTER_STREAM_ID
from .session_mailbox_tools import current_session_name

_LOG = get_logger("life_engine.history")
_SCHEMA = json.loads(
    Path(__file__).with_name("history.schema.json").read_text(encoding="utf-8")
)


def settings(service: Any) -> Any:
    """Use the active plugin's config, or the declared defaults at discovery time."""
    cfg = getattr(getattr(service, "plugin", None), "config", None)
    return (
        getattr(cfg, "session_history", None)
        or LifeEngineConfig.SessionHistorySection()
    )


async def resolve_access(tool: BaseTool, service: Any) -> HistoryAccess:
    """Resolve the physical destination separately from the reason for waking."""
    session = current_session_name(tool)
    sid = tool.get_current_stream_id()
    extra = getattr(tool.trigger_message, "extra", None) or {}
    mail = sid == SESSION_MAIL_CHATTER_STREAM_ID
    heartbeat = session == "heartbeat"
    wake = any(
        extra.get(key) is True
        for key in (
            "is_proactive_opportunity_trigger",
            "is_initiative_outreach_trigger",
            "is_inner_return_trigger",
            "is_personal_opportunity_trigger",
        )
    )
    routes = {}
    registry = service.consciousness_registry
    for route in await load_reachable_surfaces():
        owner = registry.get_for_stream(route.stream_id)
        if getattr(owner, "instance_id", "") == "chat_global" and getattr(
            owner, "is_active", False
        ):
            routes[route.stream_id] = route
    if not (mail or heartbeat):
        here = routes.get(sid)
        if not here:
            raise HistoryError("scope_unavailable")
        # A group cannot traverse a shared Session. A private chat can only
        # follow explicit locations belonging to the same resolved person.
        routes = {
            k: r
            for k, r in routes.items()
            if k == sid
            or (
                here.chat_type == r.chat_type == "private"
                and here.audience_ref.startswith("person:")
                and here.audience_ref == r.audience_ref
            )
        }
    return HistoryAccess(
        session,
        sid,
        "" if mail or heartbeat or wake else sid,
        routes,
        mail or heartbeat,
    )


class SessionHistoryTool(BaseTool):
    """Read only. Model inputs never choose a Session or grant authorization."""

    tool_name = "history"
    tool_description = _SCHEMA["function"]["description"]
    chatter_allow: ClassVar[list[str]] = ["life_chatter", "life_engine_internal"]
    auto_reason_parameter: ClassVar[bool] = False

    @classmethod
    def to_schema(cls) -> dict[str, Any]:
        from copy import deepcopy

        cfg = settings(get_life_engine_service())
        schema = deepcopy(_SCHEMA)
        schema["function"]["parameters"]["properties"]["limit"].update(
            default=cfg.page_size, maximum=cfg.max_items
        )
        return schema

    async def execute(self, **kwargs: Any) -> tuple[bool, str]:
        """Return compact JSON verbatim so the same UTF-8 budget applies in both loops."""
        try:
            service, actor = _service_actor(self)
            if actor != "chat_global":
                raise HistoryError("scope_unavailable")
            cfg = settings(service)
            if not cfg.enabled:
                raise HistoryError("disabled")
            async with asyncio.timeout(12):
                access = await resolve_access(self, service)
                history = SessionHistory(
                    service._get_life_event_store(), access, cfg, service=service
                )
                data = await history.read(**kwargs)
                rendered = pack(data)
                if len(rendered.encode()) > cfg.max_bytes:
                    raise HistoryError("history_budget_too_small")
                return True, rendered
        except HistoryError as exc:
            return False, pack({"error": str(exc)})
        except PermissionError:
            return False, pack({"error": "scope_unavailable"})
        except TimeoutError:
            return False, pack({"error": "history_timeout"})
        except Exception as exc:
            _LOG.warning(
                "Session history unavailable: error_type=%s", type(exc).__name__
            )
            return False, pack({"error": "history_unavailable"})
