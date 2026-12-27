from __future__ import annotations

import html
import logging
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, quote_plus, urlencode

from fastapi import HTTPException, Path as PathParameter, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.requests import ClientDisconnect

from ...asset_version import asset_version
from ..config.settings import TrainingHubSettings
from ..core.auth_flow import _create_auth_flow, _load_auth_flow
from ..core.common import _format_file_size, _request_client_ip

logger = logging.getLogger(__name__)

# A larger number does not fit into the database and would end in a server error.
RowId = Annotated[int, PathParameter(ge=1, le=2**63 - 1)]
# Where somebody lands whose confirmation is over. The cookie that knew the page is gone by then.
CONFIRMATION_OVER = "/account/security?error=" + quote_plus(
    "This confirmation is no longer valid. It was already used or replaced by a newer one, or its 10 minutes are over."
)
_HUB_CSS = f"/css/hub.css?v={asset_version(Path(__file__).resolve().parents[3])}"
ACCOUNT_CONFIRM_COOKIE_NAME = "training_hub_account_confirm"
ACCOUNT_CONFIRM_TTL_MINUTES = 10
ADMIN_CONFIRM_COOKIE_NAME = "training_hub_admin_confirm"
ADMIN_CONFIRM_TTL_MINUTES = 10


def set_flow_cookie(
    response: Response, settings: TrainingHubSettings, name: str, token: str, ttl_minutes: int
) -> None:
    response.set_cookie(
        name,
        token,
        httponly=True,
        samesite="strict",
        secure=settings.enforce_https,
        max_age=ttl_minutes * 60,
        path="/",
    )


def set_account_confirm_cookie(response: Response, settings: TrainingHubSettings, token: str) -> None:
    set_flow_cookie(response, settings, ACCOUNT_CONFIRM_COOKIE_NAME, token, ACCOUNT_CONFIRM_TTL_MINUTES)


def same_site_redirect(url: str) -> HTMLResponse:
    """Go on to ``url`` from a page of this site instead of with a redirect.

    Browsers judge a whole chain of redirects by where it began. After a visit to a login provider they
    leave out the SameSite=Strict session cookie, and after a submitted form ``form-action 'self'`` blocks
    the way to the provider. A page in between starts a new navigation from this site.
    """
    target = html.escape(quote(url, safe=":/%#?=@[]!$&'()*+,;"), quote=True)
    return HTMLResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta http-equiv="refresh" content="0;url={target}"><title>Redirecting</title>'
        f'<link rel="stylesheet" href="{_HUB_CSS}"></head>'
        f'<body><a class="btn btn-gold passing" href="{target}">Continue</a></body></html>'
    )


def redirect_with_message(path: str, **message: str) -> RedirectResponse:
    """Answer a sent form with a page and its message. Reloading that page does not send the form again.

    The message becomes part of an address, and the server logs addresses: it must not name anybody.
    """
    return RedirectResponse(url=f"{path}?{urlencode(message)}", status_code=303)


def require_admin(request: Request) -> tuple[Any, RedirectResponse | None]:
    """Return the signed-in admin, or where to send a visitor who is not signed in. Other users are refused."""
    user = request.state.user
    if user is None:
        return None, RedirectResponse(url="/login", status_code=303)
    if int(user["is_admin"]) != 1:
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user, None


def start_account_confirm_response(
    settings: TrainingHubSettings,
    *,
    user_id: int,
    page: str,
    action: str,
    values: dict[str, str] | None,
) -> RedirectResponse:
    flow = _create_auth_flow(
        settings,
        user_id=int(user_id),
        flow_type="account-confirm",
        payload={
            "page": str(page or "security"),
            "action": str(action or ""),
            "values": dict(values or {}),
        },
        ttl_minutes=ACCOUNT_CONFIRM_TTL_MINUTES,
    )
    response = RedirectResponse(url="/account/confirm", status_code=303)
    set_account_confirm_cookie(response, settings, str(flow["token"]))
    return response


def create_admin_confirmation(response: Response, settings: TrainingHubSettings, *, user_id: int, session_id: int) -> None:
    """Open the sensitive admin actions for some minutes, for this session only."""
    flow = _create_auth_flow(
        settings,
        user_id=user_id,
        flow_type="admin-confirm",
        payload={"session_id": session_id},
        ttl_minutes=ADMIN_CONFIRM_TTL_MINUTES,
    )
    set_flow_cookie(response, settings, ADMIN_CONFIRM_COOKIE_NAME, str(flow["token"]), ADMIN_CONFIRM_TTL_MINUTES)


def ask_admin_to_confirm(
    request: Request, settings: TrainingHubSettings, user: dict[str, Any], *, back: str
) -> RedirectResponse | None:
    """Return ``None`` if the admin has just confirmed with GitHub, otherwise the way to do it.

    A stolen session is not enough for the actions behind this. ``back`` is the page to repeat the action on.
    """
    flow = _load_auth_flow(
        settings, token=str(request.cookies.get(ADMIN_CONFIRM_COOKIE_NAME, "")), flow_type="admin-confirm"
    )
    if (
        bool(flow["ok"])
        and int(flow["user_id"]) == int(user["id"])
        and flow["payload"].get("session_id") == request.state.session_id
    ):
        return None
    return start_account_confirm_response(
        settings, user_id=int(user["id"]), page="security", action="admin-confirm", values={"back": back}
    )


def request_meta(request: Request, settings: TrainingHubSettings) -> tuple[str, str]:
    source_ip = _request_client_ip(request, settings)
    user_agent = str(request.headers.get("user-agent", ""))
    return source_ip, user_agent


def prometheus_metrics(snapshot: dict[str, Any]) -> str:
    totals = snapshot.get("totals", {})
    events = snapshot.get("events", {})
    alerts = snapshot.get("alerts", {})
    window_minutes = int(snapshot.get("window_minutes", 15))
    lines = [
        "# HELP scamscreener_users_total Total users.",
        "# TYPE scamscreener_users_total gauge",
        f"scamscreener_users_total {int(totals.get('users', 0))}",
        "# HELP scamscreener_uploads_total Total uploads.",
        "# TYPE scamscreener_uploads_total gauge",
        f"scamscreener_uploads_total {int(totals.get('uploads', 0))}",
        "# HELP scamscreener_training_cases_total Total training cases.",
        "# TYPE scamscreener_training_cases_total gauge",
        f"scamscreener_training_cases_total {int(totals.get('training_cases', 0))}",
        "# HELP scamscreener_training_runs_total Total training runs.",
        "# TYPE scamscreener_training_runs_total gauge",
        f"scamscreener_training_runs_total {int(totals.get('training_runs', 0))}",
        "# HELP scamscreener_audit_logs_total Total audit log entries.",
        "# TYPE scamscreener_audit_logs_total gauge",
        f"scamscreener_audit_logs_total {int(totals.get('audit_logs', 0))}",
        "# HELP scamscreener_login_failures_recent Login failures+lockouts in alert window.",
        "# TYPE scamscreener_login_failures_recent gauge",
        f"scamscreener_login_failures_recent {int(events.get('login_failures_total', 0))}",
        "# HELP scamscreener_security_alert_failed_login_spike 1 when login failure alert threshold exceeded.",
        "# TYPE scamscreener_security_alert_failed_login_spike gauge",
        f"scamscreener_security_alert_failed_login_spike {int(alerts.get('failed_login_spike', 0))}",
        "# HELP scamscreener_security_alert_window_minutes Current security alert window size in minutes.",
        "# TYPE scamscreener_security_alert_window_minutes gauge",
        f"scamscreener_security_alert_window_minutes {window_minutes}",
        "",
    ]
    return "\n".join(lines)


async def read_upload_bytes(upload_file: UploadFile, max_bytes: int, chunk_size: int = 64 * 1024) -> bytes:
    payload = bytearray()
    while True:
        chunk = await upload_file.read(chunk_size)
        if not chunk:
            break
        payload.extend(chunk)
        if len(payload) > max_bytes:
            raise HTTPException(
                status_code=413, detail=f"The file is bigger than the limit of {_format_file_size(max_bytes)}."
            )
    return bytes(payload)


async def read_request_bytes(request: Request, max_bytes: int) -> bytes:
    payload = bytearray()
    try:
        async for chunk in request.stream():
            payload.extend(chunk)
            if len(payload) > max_bytes:
                raise HTTPException(status_code=413, detail=f"File exceeds limit ({max_bytes} bytes).")
    except ClientDisconnect as exception:
        raise HTTPException(status_code=400, detail="The upload was interrupted.") from exception
    return bytes(payload)
