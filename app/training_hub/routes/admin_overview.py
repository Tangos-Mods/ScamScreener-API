from __future__ import annotations

from fastapi import FastAPI, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from ..core.hub_core import (
    _create_audit_log,
    _delete_rejected_training_case_content,
    _render_admin,
    _run_retention_cleanup,
    _run_training_pipeline,
    _validate_csrf_token,
)
from ..config.settings import TrainingHubSettings
from .public_utils import (
    redirect_with_message as _redirect_with_message,
    request_meta as _request_meta,
    require_admin as _require_admin,
)


def _retention_notice(cleanup: dict[str, int]) -> str:
    """Name what an admin knows from the pages. The audit log has every number."""
    deleted = [
        f"{cleanup[key]:,} {singular if cleanup[key] == 1 else plural}"
        for key, singular, plural in (
            ("uploads", "upload", "uploads"),
            ("bundles", "bundle", "bundles"),
            ("sessions", "session", "sessions"),
            ("backups", "backup", "backups"),
            ("audit_logs", "audit log entry", "audit log entries"),
        )
        if cleanup[key] > 0
    ]
    if not deleted:
        return "No uploads, bundles, sessions, backups or audit log entries were old enough to delete."
    return f"Old data deleted: {', '.join(deleted)}."


def register_admin_overview_routes(app: FastAPI, settings: TrainingHubSettings) -> None:
    @app.get("/admin", response_class=HTMLResponse)
    async def admin_dashboard(request: Request, notice: str = "", error: str = ""):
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
            page="overview",
        )

    @app.get("/admin/users", response_class=HTMLResponse)
    async def admin_users_page(request: Request, notice: str = "", error: str = ""):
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
            page="users",
        )

    @app.get("/admin/cases", response_class=HTMLResponse)
    async def admin_cases_page(request: Request, notice: str = "", error: str = ""):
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
            page="cases",
        )

    @app.get("/admin/runs", response_class=HTMLResponse)
    async def admin_runs_page(request: Request, notice: str = "", error: str = ""):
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
            page="runs",
        )

    @app.get("/admin/system", response_class=HTMLResponse)
    async def admin_system_page(request: Request, notice: str = "", error: str = ""):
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
            page="system",
        )

    @app.post("/admin/train", response_class=HTMLResponse)
    async def admin_train(request: Request, csrf_token: str = Form(...)):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        result = await run_in_threadpool(_run_training_pipeline, settings, int(user["id"]))
        result_status = str(result.get("status", "unknown"))
        source_ip, user_agent = _request_meta(request, settings)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action=f"training.bundle.{result_status}",
            target_type="training_run",
            target_id=result.get("run_id"),
            details=str(result.get("message", "Training bundle created.")),
            source_ip=source_ip,
            user_agent=user_agent,
        )

        if result_status == "failed":
            return _redirect_with_message("/admin/runs", error=str(result.get("message", "Pipeline failed.")))
        return _redirect_with_message("/admin/runs", notice=str(result.get("message", "Pipeline completed.")))

    @app.post("/admin/retention/run", response_class=HTMLResponse)
    async def admin_run_retention(request: Request, return_to: str = Form(default=""), csrf_token: str = Form(...)):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        cleanup = await run_in_threadpool(_run_retention_cleanup, settings)
        summary = (
            f"Retention cleanup completed. Sessions: {cleanup['sessions']}, "
            f"Reset tokens: {cleanup['password_reset_tokens']}, "
            f"Legacy MFA challenges: {cleanup['admin_mfa_challenges']}, "
            f"Auth flows: {cleanup.get('auth_flow_tokens', 0)}, "
            f"Audit logs: {cleanup['audit_logs']}, "
            f"Uploads: {cleanup['uploads']}, Bundles: {cleanup['bundles']}, "
            f"Backups: {cleanup.get('backups', 0)}, "
            f"Rate-limit rows: {cleanup['rate_limit_hits']}."
        )
        source_ip, user_agent = _request_meta(request, settings)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="retention.cleanup.completed",
            target_type="system",
            target_id=None,
            details=summary,
            source_ip=source_ip,
            user_agent=user_agent,
        )
        page = "/admin/system" if return_to == "/admin/system" else "/admin"
        return _redirect_with_message(page, notice=_retention_notice(cleanup))

    @app.post("/admin/cases/rejected/delete", response_class=HTMLResponse)
    async def admin_delete_rejected_cases(request: Request, csrf_token: str = Form(...)):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        result = await run_in_threadpool(_delete_rejected_training_case_content, settings.database_path)
        deleted_cases = int(result.get("deleted_cases", 0))
        if deleted_cases == 0:
            return _redirect_with_message("/admin", notice="No rejected case has content left to delete.")

        summary = f"Deleted content for {deleted_cases} rejected cases and kept their case IDs blocked."
        source_ip, user_agent = _request_meta(request, settings)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="case.rejected.content_deleted",
            target_type="system",
            target_id=None,
            details=summary,
            source_ip=source_ip,
            user_agent=user_agent,
        )
        cases = "rejected case" if deleted_cases == 1 else "rejected cases"
        return _redirect_with_message("/admin", notice=f"Deleted the content of {deleted_cases:,} {cases}.")
