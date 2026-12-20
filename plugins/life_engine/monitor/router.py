"""life 与 chatter 联合消息时间线可视化。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from fastapi.responses import HTMLResponse, JSONResponse

from src.app.plugin_system.base import BaseRouter

from ..service.static_page import render_dashboard
from .history import DashboardHistory, HistoryError

if TYPE_CHECKING:
    from ..core.plugin import LifeEnginePlugin


class MessageTimelineRouter(BaseRouter):
    """联合消息时间线面板。"""

    router_name = "message_timeline"
    router_description = "Life / Chatter Message Timeline"
    custom_route_path = "/message_timeline"

    def register_endpoints(self) -> None:
        @self.app.get("/", response_class=HTMLResponse)
        async def get_dashboard() -> Any:
            return render_dashboard(
                "life_message_dashboard.html",
                "Message Timeline Dashboard",
            )

        @self.app.get("/api/snapshot")
        async def get_snapshot(
            event_limit: int = 24,
            stream_limit: int = 12,
            message_limit: int = 8,
        ) -> Any:
            plugin: "LifeEnginePlugin" = self.plugin  # type: ignore
            service = plugin.service
            snapshot = await service.get_message_observability_snapshot(
                event_limit=event_limit,
                stream_limit=stream_limit,
                message_limit=message_limit,
            )
            return snapshot

        @self.app.get("/api/stream/{stream_id}")
        async def get_stream_snapshot(stream_id: str) -> Any:
            plugin: "LifeEnginePlugin" = self.plugin  # type: ignore
            service = plugin.service
            snapshot = await service.get_message_observability_snapshot(
                stream_limit=50, message_limit=20
            )
            for stream in snapshot.get("streams", []):
                if str(stream.get("stream_id", "")) == stream_id:
                    return stream
            return JSONResponse(content={"error": "stream not found"}, status_code=404)

        @self.app.get("/api/history_search")
        async def history_search(
            query: str = "",
            stream_id: str = "",
            cross_stream: bool = True,
            limit: int = 20,
            cursor: str = "",
        ) -> Any:
            plugin: "LifeEnginePlugin" = self.plugin  # type: ignore
            history = DashboardHistory(plugin.config.history_retrieval)
            try:
                return await history.search(
                    query=query,
                    stream_id=stream_id,
                    limit=limit,
                    cursor=cursor,
                    cross_stream=cross_stream,
                )
            except HistoryError as exc:
                return JSONResponse(
                    content={"error": {"code": exc.code, "message": str(exc)}},
                    status_code=400,
                )
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Dashboard history unavailable: %s", type(exc).__name__
                )
                return JSONResponse(
                    content={
                        "error": {
                            "code": "evidence_store_unavailable",
                            "message": "message store is unavailable",
                        }
                    },
                    status_code=503,
                )
