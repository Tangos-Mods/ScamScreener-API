from __future__ import annotations

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..config.settings import SESSION_COOKIE_NAME, TrainingHubSettings
from ..core.account_ops import _find_client_identity_to_link, _user_linked_client_identities
from ..core.external_auth import (
    external_auth_provider_display_name,
    external_auth_provider_enabled,
    external_identities_for_user,
)
from ..core.hub_core import (
    _create_audit_log,
    _delete_user_account,
    _link_client_identity_to_user,
    _purge_user_uploads,
    _refresh_user,
    _render_account,
    _render_dashboard,
    _revoke_other_user_sessions,
    _revoke_user_session_by_id,
    _unlink_client_identity_from_user,
    _validate_csrf_token,
)
from ..core.auth_flow import (
    _consume_auth_flow_by_id,
    _create_auth_flow,
    _load_auth_flow,
)
from ..core.data_exports import DataExportError, _build_user_data_export_archive
from .public_auth_external import remember_browser, start_external_auth
from .public_utils import (
    ACCOUNT_CONFIRM_COOKIE_NAME,
    CONFIRMATION_OVER,
    RowId,
    create_admin_confirmation,
    logger,
    redirect_with_message,
    request_meta as _request_meta,
    same_site_redirect,
    set_flow_cookie,
    start_account_confirm_response,
)

_DATA_EXPORT_COOKIE_NAME = "training_hub_data_export"
_DATA_EXPORT_TTL_MINUTES = 15


def _clear_account_confirm_cookie(response: Response, settings: TrainingHubSettings) -> None:
    _clear_flow_cookie(response, settings, ACCOUNT_CONFIRM_COOKIE_NAME)


def _clear_flow_cookie(response: Response, settings: TrainingHubSettings, name: str) -> None:
    response.delete_cookie(
        name,
        httponly=True,
        samesite="strict",
        secure=settings.enforce_https,
        path="/",
    )


def _account_action_metadata(action: str) -> dict[str, str]:
    metadata = {
        "client-link": {
            "page": "clients",
            "title": "Link this client",
            "description": "Its uploads, old and new, then belong to your account.",
        },
        "client-unlink": {
            "page": "clients",
            "title": "Unlink this client",
            "description": "Its uploads stay on the hub, but they leave your account.",
        },
        "data-export-request": {
            "page": "privacy",
            "title": "Download your data",
            "description": "Afterwards you can download everything the hub stores about you as a ZIP file.",
        },
        "data-purge": {
            "page": "privacy",
            "title": "Delete your uploads and cases",
            "description": "Every file you uploaded or a linked client sent is deleted, and every case that only you sent in. There is no undo.",
        },
        "account-delete": {
            "page": "privacy",
            "title": "Delete your account",
            "description": "Your account is deleted completely, with its linked client IDs, every file you uploaded or a linked client sent and every case that only you sent in. There is no undo.",
        },
        "admin-confirm": {
            "page": "security",
            "title": "Confirm that it is you",
            "description": "This admin action needs a fresh confirmation. Afterwards you are back on the page and can repeat it. The confirmation lasts 10 minutes.",
        },
    }
    return dict(metadata.get(str(action), {}))


def _account_action_page(payload: dict[str, str]) -> str:
    base_action = str(payload.get("action", "")).split(":", 1)[0]
    metadata = _account_action_metadata(base_action)
    return metadata.get("page", str(payload.get("page", "security") or "security"))


def _account_action_summary(payload: dict[str, str]) -> str:
    base_action = str(payload.get("action", "")).split(":", 1)[0]
    values = dict(payload.get("values", {})) if isinstance(payload.get("values"), dict) else {}
    if base_action in {"client-link", "client-unlink"} and values.get("client_id"):
        return f"Client ID: {values['client_id']}"
    return ""


def _load_account_confirm_flow(request: Request, settings: TrainingHubSettings) -> dict:
    flow_token = str(request.cookies.get(ACCOUNT_CONFIRM_COOKIE_NAME, "")).strip()
    if not flow_token:
        return {"ok": False, "error": "Confirmation required.", "status_code": 400}
    return _load_auth_flow(settings, token=flow_token, flow_type="account-confirm")


def _load_data_export_flow(request: Request, settings: TrainingHubSettings, user: dict) -> dict | None:
    """The permission to download the data once, or ``None``."""
    flow = _load_auth_flow(
        settings, token=str(request.cookies.get(_DATA_EXPORT_COOKIE_NAME, "")), flow_type="data-export"
    )
    return flow if bool(flow["ok"]) and int(flow["user_id"]) == int(user["id"]) else None


def _account_confirm_context(
    request: Request,
    *,
    settings: TrainingHubSettings,
    user: dict,
    flow: dict,
    notice: str = "",
    error: str = "",
) -> dict:
    payload = dict(flow.get("payload", {}))
    base_action = str(payload.get("action", "")).split(":", 1)[0]
    metadata = _account_action_metadata(base_action)
    linked_identities = external_identities_for_user(settings, int(user["id"]))
    provider_options: list[dict[str, str]] = []
    seen_providers: set[str] = set()
    for row in linked_identities:
        provider_name = str(row.get("provider", "")).strip().lower()
        if not provider_name or provider_name in seen_providers:
            continue
        if not external_auth_provider_enabled(settings, provider_name):
            continue
        seen_providers.add(provider_name)
        provider_options.append({"name": provider_name, "label": external_auth_provider_display_name(provider_name)})
    return {
        "request": request,
        "current_user": user,
        "csrf_token": getattr(request.state, "csrf_token", ""),
        "notice": notice,
        "error": error,
        "account_page": _account_action_page(payload),
        "back_url": str(dict(payload.get("values") or {}).get("back") or f"/account/{_account_action_page(payload)}"),
        "confirm_title": metadata.get("title", "Confirm account action"),
        "confirm_description": metadata.get("description", "Verify this action before it is applied."),
        "confirm_summary": _account_action_summary(payload),
        "confirm_flow_id": int(flow["id"]),
        "confirm_flow_expires_at": str(flow.get("expires_at", "")),
        "confirm_provider_options": provider_options,
    }


def _account_security_redirect() -> RedirectResponse:
    return RedirectResponse(url="/account/security", status_code=303)


def _action_values(**values: str) -> dict[str, str]:
    return {key: str(value) for key, value in values.items() if str(value or "")}


async def _render_account_action(
    *,
    app: FastAPI,
    request: Request,
    settings: TrainingHubSettings,
    user: dict,
    page: str,
    active_action: str,
    action_error: str,
    status_code: int = 400,
    action_values: dict[str, str] | None = None,
):
    return await run_in_threadpool(
        _render_account,
        request=request,
        templates=app.state.templates,
        settings=settings,
        user=user,
        error="",
        status_code=status_code,
        page=page,
        active_action=active_action,
        action_values=action_values,
        action_error=action_error,
    )


async def _execute_confirmed_account_action(
    *,
    app: FastAPI,
    request: Request,
    settings: TrainingHubSettings,
    user: dict,
    payload: dict[str, str],
    method: str,
):
    action = str(payload.get("action", "")).split(":", 1)[0]
    page = _account_action_page(payload)
    values = dict(payload.get("values", {})) if isinstance(payload.get("values"), dict) else {}
    source_ip, user_agent = _request_meta(request, settings)

    if action == "client-link":
        link_result = await run_in_threadpool(_link_client_identity_to_user, settings.database_path, int(user["id"]), str(values.get("client_id", "")))
        if not bool(link_result.get("ok")):
            return await run_in_threadpool(
                _render_account,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error=str(link_result.get("error", "Client ID could not be linked.")),
                status_code=int(link_result.get("status_code", 400)),
                page=page,
            )
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="account.client_identity.linked",
            target_type="client_identity",
            target_id=int(link_result["client_identity_id"]),
            details=(
                f"Linked client ID {link_result['normalized_client_id']} after step-up auth using {method}. "
                f"Historical uploads: {int(link_result['upload_count'])}, cases: {int(link_result['case_count'])}."
            ),
            source_ip=source_ip,
            user_agent=user_agent,
        )
        refreshed_user = await run_in_threadpool(_refresh_user, settings.database_path, int(user["id"])) or user
        return await run_in_threadpool(
            _render_account,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=refreshed_user,
            notice=f"Client ID {link_result['normalized_client_id']} linked.",
            page=page,
        )

    if action == "client-unlink":
        unlink_result = await run_in_threadpool(
            _unlink_client_identity_from_user,
            settings.database_path,
            int(user["id"]),
            int(values.get("client_identity_id", "0") or 0),
        )
        if not bool(unlink_result.get("ok")):
            return await run_in_threadpool(
                _render_account,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error=str(unlink_result.get("error", "Client ID could not be unlinked.")),
                status_code=int(unlink_result.get("status_code", 400)),
                page=page,
            )
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="account.client_identity.unlinked",
            target_type="client_identity",
            target_id=int(unlink_result["client_identity_id"]),
            details=(
                f"Unlinked client ID {unlink_result['normalized_client_id']} after step-up auth using {method}. "
                f"Historical uploads detached: {int(unlink_result['upload_count'])}, cases: {int(unlink_result['case_count'])}."
            ),
            source_ip=source_ip,
            user_agent=user_agent,
        )
        refreshed_user = await run_in_threadpool(_refresh_user, settings.database_path, int(user["id"])) or user
        return await run_in_threadpool(
            _render_account,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=refreshed_user,
            notice=f"Client ID {unlink_result['normalized_client_id']} unlinked.",
            page=page,
        )

    if action == "data-export-request":
        flow = await run_in_threadpool(
            _create_auth_flow,
            settings,
            user_id=int(user["id"]),
            flow_type="data-export",
            payload={},
            ttl_minutes=_DATA_EXPORT_TTL_MINUTES,
        )
        response = RedirectResponse(url="/account/privacy", status_code=303)
        set_flow_cookie(response, settings, _DATA_EXPORT_COOKIE_NAME, str(flow["token"]), _DATA_EXPORT_TTL_MINUTES)
        return response

    if action == "data-purge":
        purge_result = await run_in_threadpool(_purge_user_uploads, settings, int(user["id"]))
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="account.data.purged",
            target_type="user",
            target_id=int(user["id"]),
            details=(
                f"Purged own uploads and cases after step-up auth using {method}. "
                f"Uploads deleted: {int(purge_result['deleted_uploads'])}, "
                f"cases deleted: {int(purge_result['deleted_cases'])}, cases rebuilt: {int(purge_result['rebuilt_cases'])}."
            ),
            source_ip=source_ip,
            user_agent=user_agent,
        )
        refreshed_user = await run_in_threadpool(_refresh_user, settings.database_path, int(user["id"])) or user
        return await run_in_threadpool(
            _render_account,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=refreshed_user,
            notice=(
                f"Deleted {int(purge_result['deleted_uploads'])} uploads. "
                f"Cases removed: {int(purge_result['deleted_cases'])}, rebuilt from remaining uploads: {int(purge_result['rebuilt_cases'])}."
            ),
            page=page,
        )

    if action == "admin-confirm":
        if int(user["is_admin"]) != 1:
            raise HTTPException(status_code=403, detail="Admin access required.")
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="admin.confirmed",
            target_type="user",
            target_id=int(user["id"]),
            details=f"Confirmed admin actions using {method}.",
            source_ip=source_ip,
            user_agent=user_agent,
        )
        response = redirect_with_message(str(values["back"]), notice="Confirmed for 10 minutes. Please repeat the action.")
        await run_in_threadpool(
            create_admin_confirmation,
            response,
            settings,
            user_id=int(user["id"]),
            session_id=int(request.state.session_id),
        )
        return response

    if action == "account-delete":
        delete_result = await run_in_threadpool(_delete_user_account, settings, int(user["id"]))
        if not bool(delete_result.get("ok")):
            return await run_in_threadpool(
                _render_account,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error=str(delete_result.get("error", "Account deletion failed.")),
                status_code=int(delete_result.get("status_code", 400)),
                page=page,
            )
        response = RedirectResponse(url="/login?notice=Account+deleted", status_code=303)
        response.delete_cookie(
            SESSION_COOKIE_NAME,
            httponly=True,
            samesite="strict",
            secure=settings.enforce_https,
            path="/",
        )
        _clear_account_confirm_cookie(response, settings)
        return response

    return await run_in_threadpool(
        _render_account,
        request=request,
        templates=app.state.templates,
        settings=settings,
        user=user,
        error="Unsupported account action.",
        status_code=400,
        page=page,
    )


def register_public_dashboard_account_routes(app: FastAPI, settings: TrainingHubSettings) -> None:
    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard(request: Request):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        return await run_in_threadpool(
            _render_dashboard,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=user,
            page="overview",
        )

    @app.get("/dashboard/uploads", response_class=HTMLResponse)
    async def dashboard_uploads(request: Request):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        return await run_in_threadpool(
            _render_dashboard,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=user,
            page="uploads",
        )

    @app.get("/dashboard/account", response_class=HTMLResponse)
    async def dashboard_account_redirect(request: Request):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        return _account_security_redirect()

    @app.get("/account/security", response_class=HTMLResponse)
    async def account_security(request: Request, notice: str = "", error: str = ""):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        return await run_in_threadpool(
            _render_account,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=user,
            notice=notice,
            error=error,
            page="security",
        )

    @app.get("/account/sessions", response_class=HTMLResponse)
    async def account_sessions(request: Request, notice: str = "", error: str = ""):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        return await run_in_threadpool(
            _render_account,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=user,
            notice=notice,
            error=error,
            page="sessions",
        )

    @app.get("/account/clients", response_class=HTMLResponse)
    async def account_clients(request: Request, notice: str = "", error: str = ""):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        return await run_in_threadpool(
            _render_account,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=user,
            notice=notice,
            error=error,
            page="clients",
        )

    @app.get("/account/privacy", response_class=HTMLResponse)
    async def account_privacy(request: Request, notice: str = "", error: str = ""):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        return await run_in_threadpool(
            _render_account,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=user,
            notice=notice,
            error=error,
            page="privacy",
            data_export_ready=await run_in_threadpool(_load_data_export_flow, request, settings, user) is not None,
        )

    @app.get("/account/confirm", response_class=HTMLResponse)
    async def account_confirm_page(request: Request, notice: str = "", error: str = ""):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        flow = await run_in_threadpool(_load_account_confirm_flow, request, settings)
        if not bool(flow.get("ok")) or int(flow["user_id"]) != int(user["id"]):
            response = RedirectResponse(url=CONFIRMATION_OVER, status_code=303)
            _clear_account_confirm_cookie(response, settings)
            return response
        action_page = f"/account/{_account_action_page(dict(flow.get('payload', {})))}"
        context = await run_in_threadpool(
            _account_confirm_context, request, settings=settings, user=user, flow=flow, notice=notice, error=error
        )
        provider_options = list(context.get("confirm_provider_options", []))
        if not provider_options:
            response = redirect_with_message(
                action_page, error="None of your linked sign-ins can confirm this at the moment."
            )
            _clear_account_confirm_cookie(response, settings)
            return response
        # The page also comes with a single provider: it says what is about to happen.
        return app.state.templates.TemplateResponse(request, "account_confirm.html", context)

    @app.get("/account/confirm/external/{provider}")
    async def account_confirm_external_start(request: Request, provider: str, flow_id: int = 0):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        flow = await run_in_threadpool(_load_account_confirm_flow, request, settings)
        # Another tab can have asked something else since the page of this link was opened.
        if not bool(flow.get("ok")) or int(flow["user_id"]) != int(user["id"]) or int(flow["id"]) != flow_id:
            response = RedirectResponse(url=CONFIRMATION_OVER, status_code=303)
            _clear_account_confirm_cookie(response, settings)
            return response
        action_page = f"/account/{_account_action_page(dict(flow.get('payload', {})))}"
        normalized_provider = str(provider or "").strip().lower()
        identities = await run_in_threadpool(external_identities_for_user, settings, int(user["id"]))
        linked_providers = {
            str(row.get("provider", "")).strip().lower()
            for row in identities
            if external_auth_provider_enabled(settings, str(row.get("provider", "")).strip().lower())
        }
        if normalized_provider not in linked_providers:
            return redirect_with_message(action_page, error="This provider is not linked to your account.")

        try:
            result = await start_external_auth(
                app, request, settings, provider=normalized_provider, confirm_flow_id=int(flow["id"])
            )
        except Exception:
            logger.exception("External confirmation could not be started for provider=%s.", normalized_provider)
            result = {"ok": False}
        if not bool(result.get("ok")):
            return redirect_with_message(action_page, error="The confirmation could not be started. Please try again.")
        response = same_site_redirect(str(result["redirect_url"]))
        remember_browser(response, settings, str(result["browser_key"]))
        return response

    @app.get("/account/confirm/complete", response_class=HTMLResponse)
    async def account_confirm_complete(request: Request):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        flow = await run_in_threadpool(_load_account_confirm_flow, request, settings)
        if not bool(flow.get("ok")) or int(flow.get("user_id", 0)) != int(user["id"]):
            response = RedirectResponse(url=CONFIRMATION_OVER, status_code=303)
            _clear_account_confirm_cookie(response, settings)
            return response
        payload = dict(flow["payload"])
        method = str(payload.get("confirmed_method", "") or "")
        if not method:
            response = RedirectResponse(url="/account/security?error=Confirmation+state+is+invalid", status_code=303)
            _clear_account_confirm_cookie(response, settings)
            return response
        if not await run_in_threadpool(_consume_auth_flow_by_id, settings, int(flow["id"])):
            response = RedirectResponse(url=CONFIRMATION_OVER, status_code=303)
            _clear_account_confirm_cookie(response, settings)
            return response
        response = await _execute_confirmed_account_action(
            app=app,
            request=request,
            settings=settings,
            user=user,
            payload=payload,
            method=method,
        )
        _clear_account_confirm_cookie(response, settings)
        return response

    @app.post("/account/sessions/revoke-others", response_class=HTMLResponse)
    async def revoke_other_sessions(request: Request, csrf_token: str = Form(...)):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        _validate_csrf_token(request, csrf_token)

        current_session_id = getattr(request.state, "session_id", None)
        revoked_count = await run_in_threadpool(
            _revoke_other_user_sessions,
            settings.database_path,
            int(user["id"]),
            int(current_session_id) if current_session_id is not None else None,
            "user-revoke-others",
        )
        source_ip, user_agent = _request_meta(request, settings)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="session.revoke.others",
            target_type="session",
            target_id=None,
            details=f"Revoked {revoked_count} other sessions.",
            source_ip=source_ip,
            user_agent=user_agent,
        )
        refreshed_user = await run_in_threadpool(_refresh_user, settings.database_path, int(user["id"])) or user
        return await run_in_threadpool(
            _render_account,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=refreshed_user,
            notice=f"Signed out everywhere else. Sessions ended: {revoked_count}.",
            page="sessions",
        )

    @app.post("/account/sessions/{session_id}/revoke", response_class=HTMLResponse)
    async def revoke_single_session(request: Request, session_id: RowId, csrf_token: str = Form(...)):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        _validate_csrf_token(request, csrf_token)

        current_session_id = getattr(request.state, "session_id", None)
        if current_session_id is not None and int(current_session_id) == int(session_id):
            return await run_in_threadpool(
                _render_account,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error="This is the device you are using. Sign it out in the menu.",
                status_code=400,
                page="sessions",
            )

        revoked = await run_in_threadpool(
            _revoke_user_session_by_id,
            settings.database_path,
            int(user["id"]),
            int(session_id),
            "user-revoke-session",
        )
        if not revoked:
            return await run_in_threadpool(
                _render_account,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error="That session has already ended.",
                status_code=404,
                page="sessions",
            )

        source_ip, user_agent = _request_meta(request, settings)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="session.revoke.one",
            target_type="session",
            target_id=int(session_id),
            details=f"Revoked session #{session_id}.",
            source_ip=source_ip,
            user_agent=user_agent,
        )
        refreshed_user = await run_in_threadpool(_refresh_user, settings.database_path, int(user["id"])) or user
        return await run_in_threadpool(
            _render_account,
            request=request,
            templates=app.state.templates,
            settings=settings,
            user=refreshed_user,
            notice=f"Signed out session {session_id}.",
            page="sessions",
        )

    @app.post("/account/clients/link", response_class=HTMLResponse)
    async def link_client_id(
        request: Request,
        client_id: str = Form(...),
        csrf_token: str = Form(...),
    ):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        _validate_csrf_token(request, csrf_token)
        client = await run_in_threadpool(
            _find_client_identity_to_link, settings.database_path, int(user["id"]), client_id
        )
        if not bool(client["ok"]):
            return await run_in_threadpool(
                _render_account,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error=str(client["error"]),
                status_code=int(client["status_code"]),
                page="clients",
                action_values=_action_values(client_id=client_id),
            )
        return await run_in_threadpool(
            start_account_confirm_response,
            settings,
            user_id=int(user["id"]),
            page="clients",
            action="client-link",
            values=_action_values(client_id=client_id),
        )

    @app.post("/account/clients/{client_identity_id}/unlink", response_class=HTMLResponse)
    async def unlink_client_id(
        request: Request,
        client_identity_id: RowId,
        csrf_token: str = Form(...),
    ):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        _validate_csrf_token(request, csrf_token)
        clients = await run_in_threadpool(_user_linked_client_identities, settings.database_path, int(user["id"]))
        client_id = next((row["normalized_client_id"] for row in clients if row["id"] == client_identity_id), "")
        return await run_in_threadpool(
            start_account_confirm_response,
            settings,
            user_id=int(user["id"]),
            page="clients",
            action="client-unlink",
            values={"client_identity_id": str(int(client_identity_id)), "client_id": client_id},
        )

    @app.post("/account/privacy/data-export/request", response_class=HTMLResponse)
    async def request_account_data_export(
        request: Request,
        csrf_token: str = Form(...),
    ):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        _validate_csrf_token(request, csrf_token)
        return await run_in_threadpool(
            start_account_confirm_response,
            settings,
            user_id=int(user["id"]),
            page="privacy",
            action="data-export-request",
            values={},
        )

    @app.post("/account/privacy/data-export/download")
    async def download_account_data_export(request: Request, csrf_token: str = Form(...)):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        _validate_csrf_token(request, csrf_token)
        flow = await run_in_threadpool(_load_data_export_flow, request, settings, user)
        if flow is None:
            return redirect_with_message(
                "/account/privacy", error="This download is no longer available. Please confirm it again."
            )
        try:
            archive_name, archive_bytes = await run_in_threadpool(
                _build_user_data_export_archive, settings, int(user["id"])
            )
        except DataExportError as exception:
            return redirect_with_message("/account/privacy", error=str(exception))
        # Only now, so that a failed attempt can be repeated.
        if not await run_in_threadpool(_consume_auth_flow_by_id, settings, int(flow["id"])):
            return redirect_with_message(
                "/account/privacy", error="This download is no longer available. Please confirm it again."
            )
        source_ip, user_agent = _request_meta(request, settings)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="account.data_export.downloaded",
            target_type="user",
            target_id=int(user["id"]),
            details="Downloaded the account data export.",
            source_ip=source_ip,
            user_agent=user_agent,
        )
        response = Response(
            content=archive_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{archive_name}"'},
        )
        _clear_flow_cookie(response, settings, _DATA_EXPORT_COOKIE_NAME)
        return response

    @app.post("/account/privacy/data/purge", response_class=HTMLResponse)
    async def purge_own_uploads_and_cases(
        request: Request,
        confirmation: str = Form(...),
        csrf_token: str = Form(...),
    ):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        _validate_csrf_token(request, csrf_token)
        if (confirmation or "").strip() != "ERASE MY DATA":
            return await _render_account_action(
                app=app,
                request=request,
                settings=settings,
                user=user,
                page="privacy",
                active_action="data-purge",
                action_error="Type ERASE MY DATA exactly to confirm deleting your uploads and cases.",
                status_code=400,
                action_values=_action_values(confirmation=confirmation),
            )
        return await run_in_threadpool(
            start_account_confirm_response,
            settings,
            user_id=int(user["id"]),
            page="privacy",
            action="data-purge",
            values={},
        )

    @app.post("/account/privacy/account/delete", response_class=HTMLResponse)
    async def delete_own_account(
        request: Request,
        confirmation: str = Form(...),
        csrf_token: str = Form(...),
    ):
        user = request.state.user
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        _validate_csrf_token(request, csrf_token)
        if (confirmation or "").strip() != "DELETE MY ACCOUNT":
            return await _render_account_action(
                app=app,
                request=request,
                settings=settings,
                user=user,
                page="privacy",
                active_action="account-delete",
                action_error="Type DELETE MY ACCOUNT exactly to confirm permanent account deletion.",
                status_code=400,
                action_values=_action_values(confirmation=confirmation),
            )
        return await run_in_threadpool(
            start_account_confirm_response,
            settings,
            user_id=int(user["id"]),
            page="privacy",
            action="account-delete",
            values={},
        )
