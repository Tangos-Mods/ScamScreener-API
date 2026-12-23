from __future__ import annotations

from urllib.parse import urlencode

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from ..core.hub_core import (
    _admin_case_detail,
    _case_list_query,
    _create_audit_log,
    _delete_training_case,
    _short_admin_case_id,
    _update_training_case_label,
    _update_training_case_status,
    _validate_csrf_token,
)
from ..config.settings import TrainingHubSettings
from .public_utils import RowId, request_meta as _request_meta, require_admin as _require_admin


def _back(request: Request, path: str, **message: str) -> RedirectResponse:
    """Back to a page with a message. Filter and order of the case list stay in the address."""
    query = "&".join(filter(None, [_case_list_query(request), urlencode(message)]))
    return RedirectResponse(url=f"{path}?{query}", status_code=303)


def register_admin_case_routes(app: FastAPI, settings: TrainingHubSettings) -> None:
    @app.get("/admin/cases/{case_db_id}", response_class=HTMLResponse)
    async def admin_case_detail_page(request: Request, case_db_id: RowId, notice: str = "", error: str = ""):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect

        details = await run_in_threadpool(_admin_case_detail, settings.database_path, case_db_id)
        if details is None:
            raise HTTPException(status_code=404, detail="Case not found.")

        context = {
            "request": request,
            "current_user": user,
            "csrf_token": getattr(request.state, "csrf_token", ""),
            "details": details,
            "list_query": _case_list_query(request),
            "notice": notice,
            "error": error,
        }
        return app.state.templates.TemplateResponse(request, "case_detail.html", context)

    @app.post("/admin/cases/{case_db_id}/status", response_class=HTMLResponse)
    async def admin_update_case_status(
        request: Request,
        case_db_id: RowId,
        action: str = Form(...),
        csrf_token: str = Form(...),
    ):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        normalized_action = str(action or "").strip().lower()
        if normalized_action not in {"approve", "reject"}:
            raise HTTPException(status_code=400, detail="Unsupported case action.")

        target_status = "approved" if normalized_action == "approve" else "rejected"
        result = await run_in_threadpool(
            _update_training_case_status,
            settings.database_path,
            case_db_id,
            status=target_status,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="Case not found.")

        if bool(result.get("changed")):
            source_ip, user_agent = _request_meta(request, settings)
            await run_in_threadpool(
                _create_audit_log,
                settings.database_path,
                actor_user_id=int(user["id"]),
                action=f"case.{target_status}",
                target_type="case",
                target_id=case_db_id,
                details=f"{target_status.capitalize()} case {result['case_id']}.",
                source_ip=source_ip,
                user_agent=user_agent,
            )

        message = {key: str(result[key]) for key in ("notice", "error") if result.get(key)}
        return _back(request, f"/admin/cases/{case_db_id}", **message)

    @app.post("/admin/cases/{case_db_id}/label", response_class=HTMLResponse)
    async def admin_update_case_label(
        request: Request,
        case_db_id: RowId,
        action: str = Form(...),
        csrf_token: str = Form(...),
    ):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        normalized_action = str(action or "").strip().lower()
        if normalized_action not in {"mark-safe", "mark-risk"}:
            raise HTTPException(status_code=400, detail="Unsupported case label action.")

        target_label = "safe" if normalized_action == "mark-safe" else "risk"
        result = await run_in_threadpool(
            _update_training_case_label,
            settings.database_path,
            case_db_id,
            label=target_label,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="Case not found.")

        if bool(result.get("changed")):
            source_ip, user_agent = _request_meta(request, settings)
            await run_in_threadpool(
                _create_audit_log,
                settings.database_path,
                actor_user_id=int(user["id"]),
                action=f"case.label.{target_label}",
                target_type="case",
                target_id=case_db_id,
                details=f"Marked case {result['case_id']} as {target_label}.",
                source_ip=source_ip,
                user_agent=user_agent,
            )

        return _back(request, f"/admin/cases/{case_db_id}", notice=str(result["notice"]))

    @app.post("/admin/cases/{case_db_id}/delete", response_class=HTMLResponse)
    async def admin_delete_case(
        request: Request,
        case_db_id: RowId,
        csrf_token: str = Form(...),
    ):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        deleted = await run_in_threadpool(_delete_training_case, settings.database_path, case_db_id)
        if deleted is None:
            raise HTTPException(status_code=404, detail="Case not found.")

        source_ip, user_agent = _request_meta(request, settings)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="case.delete",
            target_type="case",
            target_id=case_db_id,
            details=f"Deleted case {deleted['case_id']}.",
            source_ip=source_ip,
            user_agent=user_agent,
        )

        return _back(request, "/admin/cases", notice=f"Deleted case {_short_admin_case_id(deleted['case_id'])}.")
