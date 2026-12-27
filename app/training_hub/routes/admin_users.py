from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from ..core.hub_core import (
    ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN,
    ACCESS_POLICY_DISABLE_SIGNUP,
    _create_audit_log,
    _render_admin,
    _set_access_policy,
    _validate_csrf_token,
)
from ..core.account_ops import _delete_user_account
from ..core.session_auth import _revoke_non_admin_sessions
from ..infra import db as sqlite3
from ..config.settings import TrainingHubSettings
from .public_utils import (
    RowId,
    ask_admin_to_confirm as _ask_admin_to_confirm,
    redirect_with_message as _redirect_with_message,
    request_meta as _request_meta,
    require_admin as _require_admin,
)


def register_admin_user_routes(app: FastAPI, settings: TrainingHubSettings) -> None:
    def _policy_message(policy_key: str, enabled: bool) -> str:
        if policy_key == ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN:
            return "Members can no longer sign in and were signed out." if enabled else "Members can sign in again."
        if policy_key == ACCESS_POLICY_DISABLE_SIGNUP:
            return "New accounts can no longer be created." if enabled else "New accounts can be created again."
        raise ValueError(f"Unsupported policy key: {policy_key}")

    @app.post("/admin/users/access-policy", response_class=HTMLResponse)
    async def admin_update_access_policy(
        request: Request,
        policy_key: str = Form(...),
        enabled: str = Form(...),
        csrf_token: str = Form(...),
    ):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        normalized_enabled = str(enabled or "").strip().lower() in {"1", "true", "yes", "on"}
        if not normalized_enabled:
            # Letting people in needs a confirmation. Locking them out has to be quick.
            redirect = await run_in_threadpool(_ask_admin_to_confirm, request, settings, user, back="/admin/users")
            if redirect is not None:
                return redirect
        try:
            result = await run_in_threadpool(
                _set_access_policy,
                settings.database_path,
                policy_key=policy_key,
                enabled=normalized_enabled,
                actor_user_id=int(user["id"]),
            )
        except ValueError:
            return await run_in_threadpool(
                _render_admin,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error="Invalid access-control policy.",
                status_code=400,
                page="users",
            )

        if str(result["policy_key"]) == ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN and bool(result["enabled"]):
            await run_in_threadpool(_revoke_non_admin_sessions, settings.database_path, "login-disabled")

        source_ip, user_agent = _request_meta(request, settings)
        enabled_now = bool(result["enabled"])
        policy_message = _policy_message(str(result["policy_key"]), enabled_now)
        audit_action = (
            "access.login.disable"
            if str(result["policy_key"]) == ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN and enabled_now
            else "access.login.enable"
            if str(result["policy_key"]) == ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN
            else "access.signup.disable"
            if enabled_now
            else "access.signup.enable"
        )
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action=audit_action,
            target_type="system",
            target_id=None,
            details=policy_message,
            source_ip=source_ip,
            user_agent=user_agent,
        )
        return _redirect_with_message("/admin/users", notice=policy_message)

    @app.post("/admin/users/{target_user_id}/delete", response_class=HTMLResponse)
    async def admin_delete_user(
        request: Request,
        target_user_id: RowId,
        confirm_delete: str = Form(default=""),
        csrf_token: str = Form(...),
    ):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        if str(confirm_delete or "").strip().lower() not in {"yes", "on", "true", "1"}:
            return await run_in_threadpool(
                _render_admin,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error="Nothing was deleted. Tick the box to confirm it.",
                status_code=400,
                page="users",
            )

        redirect = await run_in_threadpool(_ask_admin_to_confirm, request, settings, user, back="/admin/users")
        if redirect is not None:
            return redirect

        actor_user_id = int(user["id"])

        def _delete_target_user() -> dict[str, Any]:
            with sqlite3.connect(settings.database_path) as connection:
                connection.row_factory = sqlite3.Row
                target = connection.execute(
                    "SELECT id FROM users WHERE id = ?",
                    (target_user_id,),
                ).fetchone()
                if target is None:
                    return {
                        "error": "This account does not exist any more.",
                        "status_code": 404,
                    }

                target_id = int(target["id"])

                if target_id == actor_user_id:
                    return {
                        "error": "You can delete your own account under Privacy.",
                        "status_code": 400,
                    }

                delete_result = _delete_user_account(settings, target_id)
                if not bool(delete_result.get("ok")):
                    return {
                        "error": str(delete_result.get("error", "User deletion failed.")),
                        "status_code": int(delete_result.get("status_code", 400)),
                    }

                return {
                    "audit_action": "user.delete",
                    "target_id": target_id,
                    "audit_details": (
                        f"Deleted user #{target_id}. "
                        f"Uploads deleted: {int(delete_result.get('deleted_uploads', 0))}, "
                        f"cases deleted: {int(delete_result.get('deleted_cases', 0))}, "
                        f"cases rebuilt: {int(delete_result.get('rebuilt_cases', 0))}."
                    ),
                }

        result = await run_in_threadpool(_delete_target_user)
        if "error" in result:
            return await run_in_threadpool(
                _render_admin,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error=str(result["error"]),
                status_code=int(result["status_code"]),
                page="users",
            )

        source_ip, user_agent = _request_meta(request, settings)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=actor_user_id,
            action=str(result["audit_action"]),
            target_type="user",
            target_id=int(result["target_id"]),
            details=str(result["audit_details"]),
            source_ip=source_ip,
            user_agent=user_agent,
        )

        return _redirect_with_message("/admin/users", notice="The account was deleted.")


