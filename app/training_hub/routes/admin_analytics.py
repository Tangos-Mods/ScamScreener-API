from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, StreamingResponse

from ..config.settings import TrainingHubSettings
from ..core.rendering import _render_admin
from ..core.session_auth import _current_user_from_request
from ..http.cloudflare_metrics import CloudflareMetrics
from ..http.live_api_metrics import live_api_metrics_snapshot, merge_live_api_metrics_snapshots
from ..http.persistent_api_metrics import combine_live_and_persistent_api_metrics
from .public_utils import require_admin as _require_admin

_STREAM_ACCESS_CHECK_SECONDS = 15


async def _combined_live_api_metrics_snapshot(app: FastAPI, settings: TrainingHubSettings) -> dict[str, Any]:
    local_snapshot = live_api_metrics_snapshot(app.state)
    internal_api_metrics_url = settings.internal_api_metrics_url.strip()
    remote_snapshot: dict[str, Any] | None = None

    if internal_api_metrics_url:
        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(1.0, connect=0.5),
            ) as client:
                response = await client.get(
                    internal_api_metrics_url,
                    headers={"Accept": "application/json"},
                )
                response.raise_for_status()
                remote_snapshot = response.json()
        except (httpx.HTTPError, ValueError, TypeError):
            remote_snapshot = None

    merged_live_snapshot = merge_live_api_metrics_snapshots(
        local_snapshot,
        remote_snapshot or {},
    )
    persistent_snapshot = None
    persistent_metrics = getattr(app.state, "persistent_api_metrics", None)
    if persistent_metrics is not None:
        await run_in_threadpool(persistent_metrics.flush)
        try:
            persistent_snapshot = await run_in_threadpool(
                persistent_metrics.snapshot,
                focus_entries=[
                    (str(entry.get("endpoint", "")), str(entry.get("agent", "")))
                    for entry in (merged_live_snapshot.get("entries", []) or [])
                ],
            )
        except Exception:
            persistent_snapshot = None

    snapshot = combine_live_and_persistent_api_metrics(merged_live_snapshot, persistent_snapshot)
    snapshot["apiAnswers"] = remote_snapshot is not None or not internal_api_metrics_url
    return snapshot


def register_admin_analytics_routes(app: FastAPI, settings: TrainingHubSettings) -> None:
    cloudflare = CloudflareMetrics(settings)

    @app.get("/admin/analytics", response_class=HTMLResponse)
    @app.get("/admin/analytics/statistics", response_class=HTMLResponse)
    async def admin_analytics_statistics(request: Request, notice: str = "", error: str = ""):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        return await run_in_threadpool(
            _render_admin,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=user,
            notice=notice,
            error=error,
            page="analytics_statistics",
        )

    @app.get("/admin/analytics/metrics", response_class=HTMLResponse)
    async def admin_analytics_metrics(request: Request, notice: str = "", error: str = ""):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        return await run_in_threadpool(
            _render_admin,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=user,
            notice=notice,
            error=error,
            page="analytics_metrics",
            extra_context={
                "live_api_metrics": await _combined_live_api_metrics_snapshot(request.app, settings),
                "cloudflare_configured": cloudflare.is_configured,
                "cloudflare": await cloudflare.snapshot() if cloudflare.is_configured else None,
            },
        )

    @app.get("/admin/analytics/metrics/stream")
    async def admin_analytics_metrics_stream(request: Request):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect

        async def event_stream():
            next_check = time.monotonic() + _STREAM_ACCESS_CHECK_SECONDS
            while True:
                payload = json.dumps(
                    await _combined_live_api_metrics_snapshot(request.app, settings),
                    separators=(",", ":"),
                )
                yield f"event: snapshot\ndata: {payload}\n\n"
                await asyncio.sleep(1)
                if await request.is_disconnected():
                    break
                if time.monotonic() >= next_check:
                    # The page stays open for hours. End it when the session or the admin role is gone.
                    current_user = await run_in_threadpool(_current_user_from_request, request, settings)
                    if current_user is None or int(current_user["is_admin"]) != 1:
                        break
                    next_check = time.monotonic() + _STREAM_ACCESS_CHECK_SECONDS

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
