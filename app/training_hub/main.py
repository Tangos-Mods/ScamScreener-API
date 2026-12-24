from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
from dataclasses import replace
from pathlib import Path
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

from fastapi.concurrency import run_in_threadpool
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..asset_version import asset_version
from .http.body_limit import DEFAULT_BODY_LIMIT_BYTES, FORM_OVERHEAD_BYTES, RequestBodyLimitMiddleware, announced_body_size
from .http.live_api_metrics import LiveApiRequestMetrics
from .http.persistent_api_metrics import PersistentApiMetricsRecorder
from .http.rate_limit import _DatabaseRateLimiter, _rate_limit_identity, _rate_limit_rule
from .http.security import _apply_security_headers, _is_same_origin_post, _request_is_https
from .core.hub_core import (
    _current_user_from_request,
    _ensure_storage,
    _init_database,
    _new_csrf_token,
    _process_next_data_export_request,
    _run_retention_cleanup,
)
from .core.common import _format_day_time, _format_device_name, _format_file_size, _format_integer_grouped
from .core.data_exports import _fail_interrupted_data_export_requests
from .core.external_auth import _end_sessions_without_allowed_identity, _log_access_warnings
from .core.mfa import _user_requires_admin_mfa_setup
from .core.rendering import _render_admin, _render_dashboard
from .core.storage_fs import _clear_temp_dir, _temp_dir
from .core.upload_queue import UploadQueue
from .routes import register_admin_routes, register_public_routes
from .config.settings import CSRF_COOKIE_NAME, TrainingHubSettings

logger = logging.getLogger(__name__)


def install_filtered_openapi(
    app: FastAPI,
    *,
    route_filter: Callable[[APIRoute], bool],
) -> None:
    def _custom_openapi() -> dict:
        cached_schema = app.openapi_schema
        if cached_schema is not None:
            return cached_schema

        openapi_schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=[route for route in app.routes if not isinstance(route, APIRoute) or route_filter(route)],
        )
        app.openapi_schema = openapi_schema
        return openapi_schema

    app.openapi = _custom_openapi


def _install_api_only_openapi(app: FastAPI) -> None:
    install_filtered_openapi(
        app,
        route_filter=lambda route: str(route.path).startswith("/api"),
    )


_UPLOAD_PATH = "/dashboard/upload"
_RESTORE_PATH = "/admin/backups/restore"


def _body_limit(path: str, settings: TrainingHubSettings) -> int | None:
    if path.startswith("/api/v1/client/"):
        # These routes count the bytes themselves, and the mod knows their answer.
        return None
    if path == _UPLOAD_PATH:
        return settings.max_upload_bytes + FORM_OVERHEAD_BYTES
    if path == _RESTORE_PATH:
        return settings.backup_restore_max_bytes + FORM_OVERHEAD_BYTES
    return DEFAULT_BODY_LIMIT_BYTES


def create_training_hub_app(settings: TrainingHubSettings | None = None) -> FastAPI:
    base_dir = Path(__file__).resolve().parents[2]
    settings = settings or TrainingHubSettings.from_env()
    derived_updates: dict[str, object] = {}
    if not settings.webauthn_rp_id:
        derived_rp_id = ""
        if settings.public_base_url:
            derived_rp_id = (urlsplit(settings.public_base_url).hostname or "").strip().lower()
        elif settings.allowed_hosts:
            derived_rp_id = sorted(settings.allowed_hosts)[0]
        if not derived_rp_id:
            derived_rp_id = "testserver"
        derived_updates["webauthn_rp_id"] = derived_rp_id
    if not settings.webauthn_origins:
        if settings.public_base_url:
            derived_updates["webauthn_origins"] = (settings.public_base_url,)
        elif settings.allowed_hosts:
            origin_scheme = "https" if settings.enforce_https else "http"
            derived_updates["webauthn_origins"] = tuple(
                f"{origin_scheme}://{host}"
                for host in sorted(settings.allowed_hosts)
                if host and "*" not in host
            )
        else:
            derived_updates["webauthn_origins"] = ("http://testserver", "http://localhost", "http://127.0.0.1")
    if derived_updates:
        settings = replace(settings, **derived_updates)
    if settings.enforce_https and (settings.secret_key == "change-me-in-env" or len(settings.secret_key) < 32):
        raise ValueError(
            "TRAINING_HUB_SECRET_KEY must be set to a strong value (>=32 chars) when TRAINING_HUB_ENFORCE_HTTPS=true."
        )
    _ensure_storage(settings)
    _init_database(settings.database_path)

    @contextlib.asynccontextmanager
    async def app_lifespan(app: FastAPI):
        await run_in_threadpool(_clear_temp_dir, settings)
        await run_in_threadpool(_log_access_warnings, settings)
        ended = await run_in_threadpool(_end_sessions_without_allowed_identity, settings)
        if ended:
            logger.warning("Ended the sessions of %s accounts that the login allowlists no longer cover.", ended)
        # The server keeps uploaded files here while they arrive. The container only has a small in-memory /tmp.
        previous_temp_dir = tempfile.tempdir
        tempfile.tempdir = str(_temp_dir(settings))
        try:
            async with _background_workers(app):
                yield
        finally:
            tempfile.tempdir = previous_temp_dir

    @contextlib.asynccontextmanager
    async def _background_workers(app: FastAPI):
        app.state.retention_task = None
        app.state.data_export_task = None
        app.state.data_export_wake = asyncio.Event()

        async def _data_export_worker() -> None:
            wake: asyncio.Event = app.state.data_export_wake
            close_unfinished = True
            while True:
                try:
                    if close_unfinished:
                        interrupted = await run_in_threadpool(
                            _fail_interrupted_data_export_requests, settings.database_path
                        )
                        close_unfinished = False
                        if interrupted:
                            logger.warning("Marked %s interrupted account data export requests as failed.", interrupted)
                    if await run_in_threadpool(_process_next_data_export_request, settings):
                        continue
                except Exception:
                    logger.exception("Account data export worker failed.")
                    close_unfinished = True
                # Without the timeout, a request would wait for the next one after a database error.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=60)
                wake.clear()

        app.state.data_export_task = asyncio.create_task(_data_export_worker(), name="account-data-export-worker")
        app.state.persistent_api_metrics_task = asyncio.create_task(
            _persistent_api_metrics_worker(),
            name="persistent-api-metrics-worker",
        )
        if settings.retention_auto_enabled:

            async def _retention_worker() -> None:
                interval_seconds = max(60, int(settings.retention_auto_interval_minutes) * 60)
                while True:
                    try:
                        summary = await run_in_threadpool(_run_retention_cleanup, settings)
                        logger.info("Auto retention cleanup completed: %s", summary)
                    except Exception:
                        logger.exception("Auto retention cleanup failed.")
                    await asyncio.sleep(interval_seconds)

            app.state.retention_task = asyncio.create_task(_retention_worker(), name="retention-auto-cleanup")

        try:
            yield
        finally:
            data_export_task = getattr(app.state, "data_export_task", None)
            if data_export_task is not None:
                data_export_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await data_export_task
            persistent_api_metrics_task = getattr(app.state, "persistent_api_metrics_task", None)
            if persistent_api_metrics_task is not None:
                persistent_api_metrics_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await persistent_api_metrics_task
            persistent_api_metrics = getattr(app.state, "persistent_api_metrics", None)
            if persistent_api_metrics is not None:
                await run_in_threadpool(persistent_api_metrics.flush)
            retention_task = getattr(app.state, "retention_task", None)
            if retention_task is not None:
                retention_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await retention_task

    docs_url = "/docs" if settings.api_docs_enabled else None
    redoc_url = "/redoc" if settings.api_docs_enabled else None
    openapi_url = "/openapi.json" if settings.api_docs_enabled else None
    app = FastAPI(
        title="ScamScreener Training Hub",
        version="2.0.0",
        lifespan=app_lifespan,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
    )
    if settings.allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=sorted(settings.allowed_hosts))
    app.state.settings = settings
    app.state.templates = Jinja2Templates(directory=str(base_dir / "sites"))
    app.state.templates.env.filters["day_time"] = _format_day_time
    app.state.templates.env.filters["device_name"] = _format_device_name
    app.state.templates.env.filters["file_size"] = _format_file_size
    app.state.templates.env.filters["int_grouped"] = _format_integer_grouped
    app.state.templates.env.globals["asset_version"] = asset_version(base_dir)
    app.state.rate_limiter = _DatabaseRateLimiter(settings.database_path)
    app.state.upload_queue = UploadQueue()
    app.state.live_api_metrics = LiveApiRequestMetrics()
    app.state.persistent_api_metrics = PersistentApiMetricsRecorder(settings.database_path)
    app.mount("/css", StaticFiles(directory=str(base_dir / "css")), name="css")
    app.mount("/js", StaticFiles(directory=str(base_dir / "js")), name="js")

    def _error_response(
        request: Request, status_code: int, message: str, headers: Mapping[str, str] | None = None
    ) -> Response:
        """People get a page, the mod and other API clients keep their short answers."""
        if request.url.path.startswith("/api/"):
            return PlainTextResponse(message, status_code=status_code, headers=headers)
        context = {"status_code": status_code, "message": message, "headers": headers or {}}
        return app.state.templates.TemplateResponse(
            request, "error.html", context, status_code=status_code, headers=headers
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exception: HTTPException) -> Response:
        if request.url.path.startswith("/api/"):
            return await http_exception_handler(request, exception)
        return _error_response(request, exception.status_code, str(exception.detail), exception.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exception: RequestValidationError) -> Response:
        if request.url.path.startswith("/api/"):
            return await request_validation_exception_handler(request, exception)
        return _error_response(request, 422, "The request was incomplete or had an unexpected value.")

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exception: Exception) -> Response:
        # This answer does not pass the middleware below, so it gets its headers here.
        response = _error_response(request, 500, "Internal Server Error")
        _apply_no_store_headers(response, request)
        return _apply_security_headers(response, settings.enforce_https, request.url.path)

    def _refuse_before_reading_the_body(request: Request) -> Response | None:
        """Give the answer of the routes early. A route only runs after its form was read completely."""
        path = request.url.path
        if not path.startswith(("/admin", "/account", "/dashboard")):
            return None
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        if path.startswith("/admin") and int(user["is_admin"]) != 1:
            return _error_response(request, 403, "Admin access required.")
        limit = _body_limit(path, settings)
        if path not in (_UPLOAD_PATH, _RESTORE_PATH) or announced_body_size(request.scope) <= limit:
            return None
        common = {"request": request, "templates": app.state.templates, "settings": settings, "user": user, "status_code": 413}
        message = f"The file is bigger than the limit of {_format_file_size(limit - FORM_OVERHEAD_BYTES)}."
        if path == _UPLOAD_PATH:
            return _render_dashboard(**common, page="uploads", upload_result={"error": message})
        return _render_admin(**common, page="system", error=message)

    async def _persistent_api_metrics_worker() -> None:
        while True:
            try:
                await run_in_threadpool(app.state.persistent_api_metrics.flush)
            except Exception:
                logger.exception("Persistent API metrics flush failed.")
            await asyncio.sleep(1)

    def _apply_no_store_headers(response, request: Request) -> None:
        path = request.url.path
        if (
            path.startswith(("/admin", "/dashboard", "/account", "/auth/external", "/api/v1/client/"))
            or "set-cookie" in response.headers
            # Every page shows who is signed in and contains the CSRF token.
            or response.headers.get("content-type", "").startswith("text/html")
        ):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"

    @app.middleware("http")
    async def attach_session_user(request: Request, call_next):
        if settings.enforce_https and not _request_is_https(request, settings):
            https_url = request.url.replace(scheme="https")
            redirect = RedirectResponse(url=str(https_url), status_code=307)
            _apply_no_store_headers(redirect, request)
            return _apply_security_headers(redirect, settings.enforce_https, request.url.path)

        if settings.enforce_origin_check and not _is_same_origin_post(request, settings):
            rejected = _error_response(request, 403, "Invalid request origin.")
            _apply_no_store_headers(rejected, request)
            return _apply_security_headers(rejected, settings.enforce_https, request.url.path)

        # These files are the same for everybody.
        is_static_file = request.url.path.startswith(("/css/", "/js/"))
        request.state.user = (
            None if is_static_file else await run_in_threadpool(_current_user_from_request, request, settings)
        )
        if (
            request.url.path.startswith("/admin")
            and request.state.user is not None
            and int(request.state.user.get("is_admin", 0)) == 1
        ):
            requires_setup = await run_in_threadpool(
                _user_requires_admin_mfa_setup,
                settings,
                int(request.state.user["id"]),
            )
            if requires_setup:
                redirect = RedirectResponse(url="/account/security?notice=Complete+account+authentication+setup", status_code=303)
                _apply_no_store_headers(redirect, request)
                return _apply_security_headers(redirect, settings.enforce_https, request.url.path)

        refused = None
        if request.method == "POST":
            refused = await run_in_threadpool(_refuse_before_reading_the_body, request)
        if refused is not None:
            _apply_no_store_headers(refused, request)
            return _apply_security_headers(refused, settings.enforce_https, request.url.path)

        should_manage_csrf_cookie = not is_static_file and not request.url.path.startswith("/api/")
        # Signed-in requests already have the token of their session.
        csrf_token = str(getattr(request.state, "csrf_token", "") or "")
        set_csrf_cookie = False
        if should_manage_csrf_cookie:
            csrf_cookie = str(request.cookies.get(CSRF_COOKIE_NAME, "")).strip()
            if not csrf_token:
                csrf_token = csrf_cookie if len(csrf_cookie) >= 24 else _new_csrf_token()
            set_csrf_cookie = csrf_cookie != csrf_token
        request.state.csrf_token = csrf_token
        live_metrics_token = app.state.live_api_metrics.start_request(
            request.url.path,
            str(request.headers.get("user-agent", "")),
        )
        if live_metrics_token is not None:
            app.state.persistent_api_metrics.record_request(
                live_metrics_token.bucket,
                live_metrics_token.endpoint,
                live_metrics_token.agent,
            )

        try:
            if settings.enable_rate_limit:
                rule = _rate_limit_rule(request.method, request.url.path, settings)
                if rule is not None:
                    bucket, max_requests, window_seconds = rule
                    key = f"{bucket}:{_rate_limit_identity(request, settings)}"
                    allowed, retry_after = await run_in_threadpool(
                        app.state.rate_limiter.allow,
                        key,
                        max_requests,
                        window_seconds,
                    )
                    if not allowed:
                        limited = _error_response(
                            request, 429, "Too many requests.", {"Retry-After": str(retry_after)}
                        )
                        if set_csrf_cookie:
                            limited.set_cookie(
                                CSRF_COOKIE_NAME,
                                csrf_token,
                                httponly=False,
                                samesite="strict",
                                secure=settings.enforce_https,
                                max_age=settings.session_ttl_minutes * 60,
                                path="/",
                            )
                        _apply_no_store_headers(limited, request)
                        return _apply_security_headers(limited, settings.enforce_https, request.url.path)

            response = await call_next(request)
            if should_manage_csrf_cookie and set_csrf_cookie:
                response.set_cookie(
                    CSRF_COOKIE_NAME,
                    csrf_token,
                    httponly=False,
                    samesite="strict",
                    secure=settings.enforce_https,
                    max_age=settings.session_ttl_minutes * 60,
                    path="/",
                )
            _apply_no_store_headers(response, request)
            return _apply_security_headers(response, settings.enforce_https, request.url.path)
        finally:
            app.state.live_api_metrics.finish_request(live_metrics_token)

    # Has to be added last, so that it runs first.
    app.add_middleware(
        RequestBodyLimitMiddleware,
        limit_for=lambda path: _body_limit(path, settings),
        answered_by_app=(_UPLOAD_PATH, _RESTORE_PATH),
    )
    register_public_routes(app, settings)
    register_admin_routes(app, settings)
    _install_api_only_openapi(app)
    return app


def create_app(settings: TrainingHubSettings | None = None) -> FastAPI:
    return create_training_hub_app(settings)


if __name__ == "__main__":
    import uvicorn

    runtime_settings = TrainingHubSettings.from_env()
    uvicorn.run(
        "app.training_hub.main:create_app",
        host=runtime_settings.host,
        port=runtime_settings.port,
        reload=False,
        factory=True,
    )

