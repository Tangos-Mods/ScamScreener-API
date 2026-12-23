from __future__ import annotations

from fastapi import FastAPI, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from ..config.settings import TrainingHubSettings
from ..core.hub_core import (
    _create_audit_log,
    _create_content_scrub_rule,
    _delete_content_scrub_rule,
    _render_admin,
    _validate_csrf_token,
)
from .public_utils import (
    RowId,
    redirect_with_message as _redirect_with_message,
    request_meta as _request_meta,
    require_admin as _require_admin,
)


def register_admin_scrub_rule_routes(app: FastAPI, settings: TrainingHubSettings) -> None:
    @app.get("/admin/scrub-rules", response_class=HTMLResponse)
    async def admin_scrub_rules_page(request: Request, notice: str = "", error: str = ""):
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
            page="scrub_rules",
        )

    @app.post("/admin/scrub-rules", response_class=HTMLResponse)
    async def admin_create_scrub_rule(
        request: Request,
        pattern_text: str = Form(...),
        match_mode: str = Form(...),
        use_regex: str = Form(default=""),
        csrf_token: str = Form(...),
    ):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        is_regex = str(use_regex or "").strip().lower() in {"1", "true", "yes", "on"}
        try:
            created_rule = await run_in_threadpool(
                _create_content_scrub_rule,
                settings.database_path,
                actor_user_id=int(user["id"]),
                pattern_text=pattern_text,
                match_mode=match_mode,
                use_regex=is_regex,
            )
        except ValueError as exc:
            return await run_in_threadpool(
                _render_admin,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                status_code=400,
                page="scrub_rules",
                extra_context={
                    "new_rule": {
                        "pattern_text": pattern_text,
                        "match_mode": match_mode,
                        "use_regex": is_regex,
                        "error": str(exc),
                    }
                },
            )

        source_ip, user_agent = _request_meta(request, settings)
        details = (
            f"Created content scrub rule #{int(created_rule['id'])} "
            f"mode={str(created_rule['match_mode'])} regex={bool(created_rule['use_regex'])}."
        )
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="content_scrub_rule.create",
            target_type="content_scrub_rule",
            target_id=int(created_rule["id"]),
            details=details,
            source_ip=source_ip,
            user_agent=user_agent,
        )
        return _redirect_with_message("/admin/scrub-rules", notice="Rule added.")

    @app.post("/admin/scrub-rules/{rule_id}/delete", response_class=HTMLResponse)
    async def admin_delete_scrub_rule(request: Request, rule_id: RowId, csrf_token: str = Form(...)):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        deleted_rule = await run_in_threadpool(_delete_content_scrub_rule, settings.database_path, int(rule_id))
        if deleted_rule is None:
            return await run_in_threadpool(
                _render_admin,
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error="This rule does not exist any more.",
                status_code=404,
                page="scrub_rules",
            )

        source_ip, user_agent = _request_meta(request, settings)
        details = (
            f"Deleted content scrub rule #{int(deleted_rule['id'])} "
            f"mode={str(deleted_rule['match_mode'])} regex={bool(deleted_rule['use_regex'])}."
        )
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="content_scrub_rule.delete",
            target_type="content_scrub_rule",
            target_id=int(deleted_rule["id"]),
            details=details,
            source_ip=source_ip,
            user_agent=user_agent,
        )
        return _redirect_with_message("/admin/scrub-rules", notice="Rule deleted.")
