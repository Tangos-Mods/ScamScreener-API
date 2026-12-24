from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..config.settings import SESSION_COOKIE_NAME, TrainingHubSettings
from ..core.external_auth import (
    EXTERNAL_AUTH_STATE_TTL_MINUTES,
    ExternalAuthProfile,
    _upsert_external_identity_user,
    complete_external_auth_exchange,
    create_external_auth_redirect,
    external_auth_browser_key,
    external_auth_provider_display_name,
    external_auth_provider_enabled,
    external_auth_provider_options,
    lookup_external_identity_user,
)
from ..core.hub_core import (
    _create_audit_log,
    _refresh_user,
    _revoke_session_by_token,
    _set_session_cookie,
    _validate_csrf_token,
)
from ..core.mfa import _consume_auth_flow_by_id, _create_auth_flow, _load_auth_flow_by_id
from ..core.recovery_retention import _record_failed_sign_in
from .public_utils import (
    ACCOUNT_CONFIRM_TTL_MINUTES,
    CONFIRMATION_OVER,
    logger,
    redirect_with_message,
    request_meta as _request_meta,
    same_site_redirect,
    set_account_confirm_cookie as _set_account_confirm_cookie,
)

_BROWSER_KEY_COOKIE_NAME = "training_hub_sign_in"
_START_FAILED = "The sign-in could not be started. Please try again."
_SIGN_IN_FAILED = "The sign-in did not work. Please try again."
# The login page takes its message from the address, so a link could put any text there. Only these are shown.
_LOGIN_PAGE_MESSAGES = frozenset(
    {
        "Account could not be loaded",
        "Account deleted",
        "External authentication is not configured",
        "External provider is not configured.",
        "External provider is not supported.",
        "New accounts cannot be created at the moment.",
        "Only admins can sign in at the moment.",
        "Requested provider is not available",
        "Signed out",
        "The backup was restored. Your account is not in it, so please sign in again.",
        "The external identity did not provide a verified email address for first sign-in.",
        "The sign-in was not completed.",
        "This Authelia account is not allowed to sign in.",
        "This GitHub account is not allowed to sign in.",
        "This identity is too similar to one that belongs to another account.",
        "This sign-in began in another browser. Please start again.",
        "This sign-in is no longer valid. Please start again.",
        "This sign-in took longer than 10 minutes. Please start again.",
        _START_FAILED,
        _SIGN_IN_FAILED,
    }
)


def _login_page_error(error: str) -> RedirectResponse:
    if error not in _LOGIN_PAGE_MESSAGES:
        logger.error("No login page message is registered for: %s", error)
        error = _SIGN_IN_FAILED
    return redirect_with_message("/login", error=error)


async def start_external_auth(app: FastAPI, request: Request, settings: TrainingHubSettings, **options: Any) -> dict[str, Any]:
    """Prepare the visit to a provider. The result holds the key that ``remember_browser`` has to store."""
    source_ip, user_agent = _request_meta(request, settings)
    browser_key = external_auth_browser_key(request.cookies.get(_BROWSER_KEY_COOKIE_NAME, ""))

    def _start() -> dict[str, Any]:
        return create_external_auth_redirect(
            settings, browser_key=browser_key, source_ip=source_ip, user_agent=user_agent, **options
        )

    result = await asyncio.get_running_loop().run_in_executor(app.state.external_auth_threads, _start)
    return {**result, "browser_key": browser_key}


def remember_browser(response: HTMLResponse | RedirectResponse, settings: TrainingHubSettings, browser_key: str) -> None:
    """Tie the sign-in to this browser. ``lax`` because the provider's redirect back comes from another site."""
    response.set_cookie(
        _BROWSER_KEY_COOKIE_NAME,
        browser_key,
        httponly=True,
        samesite="lax",
        secure=settings.enforce_https,
        max_age=EXTERNAL_AUTH_STATE_TTL_MINUTES * 60,
        path="/",
    )


def _clear_session_cookie(response: RedirectResponse | JSONResponse, settings: TrainingHubSettings) -> None:
    response.delete_cookie(
        SESSION_COOKIE_NAME,
        httponly=True,
        samesite="strict",
        secure=settings.enforce_https,
        path="/",
    )


def _external_auth_context(request: Request, settings: TrainingHubSettings, notice: str = "", error: str = "") -> dict:
    return {
        "request": request,
        "current_user": request.state.user,
        "csrf_token": getattr(request.state, "csrf_token", ""),
        "notice": notice if notice in _LOGIN_PAGE_MESSAGES else "",
        "error": error if error in _LOGIN_PAGE_MESSAGES else "",
        "providers": external_auth_provider_options(settings),
    }


def _complete_account_confirmation(
    settings: TrainingHubSettings,
    *,
    flow_id: int,
    provider: str,
    profile: ExternalAuthProfile,
    source_ip: str,
    user_agent: str,
) -> HTMLResponse:
    """Mark an account action as confirmed. It runs once the signed-in browser opens the last page."""
    flow = _load_auth_flow_by_id(settings, flow_id)
    if flow is None or flow["flow_type"] != "account-confirm":
        return same_site_redirect(CONFIRMATION_OVER)

    user_id = int(flow["user_id"])
    page = str(flow["payload"].get("page", "security") or "security")
    provider_label = external_auth_provider_display_name(provider)

    def _audit(action: str, details: str) -> None:
        _create_audit_log(
            settings.database_path,
            actor_user_id=user_id,
            action=action,
            target_type="user",
            target_id=user_id,
            details=details,
            source_ip=source_ip,
            user_agent=user_agent,
        )

    linked = lookup_external_identity_user(settings, profile)
    if not bool(linked.get("ok")) or int(linked["user_id"]) != user_id:
        reason = (
            f"the callback identity belongs to user #{int(linked['user_id'])}, not the current account."
            if bool(linked.get("ok"))
            else "the callback identity is not linked to this account."
        )
        _audit("auth.external.step_up.blocked", f"Rejected {provider_label} step-up because {reason}")
        message = urlencode({"error": f"You confirmed with a different {provider_label} account. Nothing was changed."})
        return same_site_redirect(f"/account/{page}?{message}")

    if not _consume_auth_flow_by_id(settings, flow_id):
        return same_site_redirect(CONFIRMATION_OVER)
    confirmed_flow = _create_auth_flow(
        settings,
        user_id=user_id,
        flow_type="account-confirm",
        payload={**flow["payload"], "confirmed_method": f"external:{provider}"},
        ttl_minutes=ACCOUNT_CONFIRM_TTL_MINUTES,
        source_ip=source_ip,
        user_agent=user_agent,
    )
    _audit("auth.external.step_up.success", f"Confirmed a sensitive account action with {provider_label}.")
    response = same_site_redirect("/account/confirm/complete")
    _set_account_confirm_cookie(response, settings, str(confirmed_flow["token"]))
    return response


def register_public_auth_external_routes(app: FastAPI, settings: TrainingHubSettings) -> None:
    # Requests to a provider can take seconds. They get a few threads of their own, so that a provider
    # that hangs cannot use up the threads that serve every other page.
    app.state.external_auth_threads = ThreadPoolExecutor(max_workers=4, thread_name_prefix="external-auth")

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, notice: str | None = None, error: str | None = None):
        if request.state.user:
            return RedirectResponse(url="/dashboard", status_code=303)
        context = _external_auth_context(request, settings, notice=notice or "", error=error or "")
        if not settings.external_auth_enabled:
            context["error"] = context["error"] or "No external authentication provider is configured."
        return app.state.templates.TemplateResponse(request, "external_login.html", context)

    @app.get("/auth/external/{provider}")
    async def external_auth_start(request: Request, provider: str, next: str = "/dashboard"):
        if request.state.user:
            return RedirectResponse(url="/dashboard", status_code=303)
        if not settings.external_auth_enabled:
            return _login_page_error("External authentication is not configured")
        if not external_auth_provider_enabled(settings, provider):
            return _login_page_error("Requested provider is not available")
        try:
            result = await start_external_auth(app, request, settings, provider=provider, next_path=next)
        except Exception:
            logger.exception("External auth start failed for provider=%s.", provider)
            return _login_page_error(_START_FAILED)
        if not bool(result.get("ok")):
            return _login_page_error(str(result["error"]))
        response = RedirectResponse(url=str(result["redirect_url"]), status_code=303)
        remember_browser(response, settings, str(result["browser_key"]))
        return response

    @app.get("/auth/external/{provider}/callback")
    async def external_auth_callback(request: Request, provider: str, code: str = "", state: str = ""):
        if not settings.external_auth_enabled:
            return _login_page_error("External authentication is not configured")
        if not external_auth_provider_enabled(settings, provider):
            return _login_page_error("Requested provider is not available")
        provider = provider.strip().lower()
        source_ip, user_agent = _request_meta(request, settings)
        browser_key = str(request.cookies.get(_BROWSER_KEY_COOKIE_NAME, ""))

        async def _refuse(error: str, details: str) -> RedirectResponse:
            await run_in_threadpool(
                _record_failed_sign_in, settings, details=details, source_ip=source_ip, user_agent=user_agent
            )
            return _login_page_error(error)

        def _exchange() -> dict[str, Any]:
            return complete_external_auth_exchange(
                settings, provider=provider, state=state, code=code, browser_key=browser_key, user_agent=user_agent
            )

        label = external_auth_provider_display_name(provider)
        try:
            result = await asyncio.get_running_loop().run_in_executor(app.state.external_auth_threads, _exchange)
            profile = result.get("profile")
            identity = f" subject={profile.subject[:64]}" if profile is not None else ""
            if not bool(result.get("ok")):
                if result.get("confirm_flow_id") is not None:
                    # Still signed in, and the question is still open: back to it instead of to the login page.
                    return same_site_redirect(
                        "/account/confirm?" + urlencode({"error": f"{result['error']} Nothing was changed."})
                    )
                return await _refuse(str(result["error"]), f"Refused {label} sign-in{identity}: {result['error']}")

            if result["confirm_flow_id"] is not None:
                return await run_in_threadpool(
                    _complete_account_confirmation,
                    settings,
                    flow_id=int(result["confirm_flow_id"]),
                    provider=provider,
                    profile=profile,
                    source_ip=source_ip,
                    user_agent=user_agent,
                )

            sign_in = await run_in_threadpool(_upsert_external_identity_user, settings, profile)
        except Exception:
            logger.exception("External auth callback failed for provider=%s.", provider)
            return _login_page_error(_SIGN_IN_FAILED)

        user_id = sign_in.get("user_id")
        if bool(sign_in.get("blocked_by_policy")) and user_id is not None:
            await run_in_threadpool(
                _create_audit_log,
                settings.database_path,
                actor_user_id=int(user_id),
                action="auth.external.login.blocked_by_policy",
                target_type="user",
                target_id=int(user_id),
                details=f"External {provider} login blocked by Disable Login policy.",
                source_ip=source_ip,
                user_agent=user_agent,
            )
            return _login_page_error(str(sign_in["error"]))
        if not bool(sign_in.get("ok")):
            return await _refuse(str(sign_in["error"]), f"Refused {label} sign-in{identity}: {sign_in['error']}")

        if await run_in_threadpool(_refresh_user, settings.database_path, int(user_id)) is None:
            return _login_page_error("Account could not be loaded")
        response = same_site_redirect(str(result["redirect_path"]))
        await run_in_threadpool(_set_session_cookie, response, settings, int(user_id), request)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user_id),
            action="auth.external.login.success",
            target_type="user",
            target_id=int(user_id),
            details=f"Signed in with {label}{identity}."
            + (" Linked this identity to the existing account." if bool(sign_in["linked"]) else ""),
            source_ip=source_ip,
            user_agent=user_agent,
        )
        return response

    @app.post("/logout")
    async def logout_user(request: Request, csrf_token: str = Form(...)):
        _validate_csrf_token(request, csrf_token)
        session_token = str(request.cookies.get(SESSION_COOKIE_NAME, "")).strip()
        source_ip, user_agent = _request_meta(request, settings)
        current_user = request.state.user
        if session_token:
            await run_in_threadpool(
                _revoke_session_by_token,
                settings.database_path,
                session_token,
                "logout",
                settings.secret_key,
            )
        if current_user is not None:
            await run_in_threadpool(
                _create_audit_log,
                settings.database_path,
                actor_user_id=int(current_user["id"]),
                action="auth.logout",
                target_type="session",
                target_id=getattr(request.state, "session_id", None),
                details="User logged out.",
                source_ip=source_ip,
                user_agent=user_agent,
            )
        response = RedirectResponse(url="/login?notice=Signed+out", status_code=303)
        _clear_session_cookie(response, settings)
        return response
