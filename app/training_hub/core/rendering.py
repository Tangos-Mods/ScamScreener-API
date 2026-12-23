from __future__ import annotations

from urllib.parse import urlencode
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from ..config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TrainingHubSettings
from .access_policies import _access_policies
from .admin_ops import (
    ADMIN_AUDIT_LOG_LIST_LIMIT,
    ADMIN_RUN_LIST_LIMIT,
    _admin_audit_logs,
    _admin_case_count,
    _admin_cases,
    _admin_runs,
    _admin_users,
    _normalize_admin_case_sort,
)
from .account_ops import _user_linked_client_identities
from .content_scrubbing import (
    CONTENT_SCRUB_MAX_RULES,
    CONTENT_SCRUB_PATTERN_MAX_LENGTH,
    _admin_content_scrub_rules,
    _quarantine_storage_summary,
)
from .data_exports import _user_data_export_requests
from .mfa import _user_requires_admin_mfa_setup
from .external_auth import external_auth_provider_options, external_identities_for_user
from .recovery import _monitoring_snapshot
from .session_auth import _user_active_sessions
from .training_data import _user_upload_summary, _user_uploads


def _legal_context(settings: TrainingHubSettings) -> dict[str, Any]:
    compliance_warnings: list[str] = []
    if not settings.site_operator_name:
        compliance_warnings.append("No operator name is configured.")
    if not settings.site_postal_address:
        compliance_warnings.append("No serviceable postal address is configured.")
    elif settings.site_postal_address.lstrip().startswith("@"):
        compliance_warnings.append(
            "The configured address looks like a handle and not like a serviceable postal address."
        )
    if not settings.site_contact_channel:
        compliance_warnings.append("No public contact channel is configured.")

    return {
        "site_project_classification": settings.site_project_classification,
        "site_operator_name": settings.site_operator_name or "Not configured",
        "site_postal_address": settings.site_postal_address or "Not configured",
        "site_contact_channel": settings.site_contact_channel or "Not configured",
        "site_privacy_contact": settings.site_privacy_contact_display or "Not configured",
        "site_hosting_location": settings.site_hosting_location,
        "public_base_url": settings.public_base_url or "Not configured",
        "site_operator_identity_complete": settings.site_operator_identity_complete,
        "compliance_warnings": compliance_warnings,
        "email_features_enabled": settings.outbound_email_enabled,
        "account_data_export_email_enabled": settings.outbound_email_enabled,
        "smtp_host": settings.smtp_host or "Not configured",
        "session_cookie_name": SESSION_COOKIE_NAME,
        "csrf_cookie_name": CSRF_COOKIE_NAME,
        "retention_sessions_days": settings.retention_sessions_days,
        "retention_password_reset_days": settings.retention_password_reset_days,
        "retention_audit_logs_days": settings.retention_audit_logs_days,
        "retention_uploads_days": settings.retention_uploads_days,
        "retention_bundles_days": settings.retention_bundles_days,
        "retention_backups_days": settings.retention_backups_days,
        "retention_rate_limit_days": settings.retention_rate_limit_days,
    }


def _admin_case_sort_link(
    filter_query: str,
    current_sort_by: str,
    current_sort_dir: str,
    target_sort_by: str,
) -> dict[str, str | bool]:
    is_active = current_sort_by == target_sort_by
    next_sort_dir = "desc" if is_active and current_sort_dir == "asc" else "asc"
    params = {
        "sort_by": target_sort_by,
        "sort_dir": next_sort_dir,
    }
    if filter_query:
        params["filter"] = filter_query
    href = "/admin/cases?" + urlencode(params)
    indicator = "↑" if is_active and current_sort_dir == "asc" else "↓" if is_active else "↕"
    aria_sort = "ascending" if is_active and current_sort_dir == "asc" else "descending" if is_active else "none"
    return {
        "href": href,
        "indicator": indicator,
        "aria_sort": aria_sort,
        "is_active": is_active,
    }


def _dashboard_context(
    request: Request,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str,
    error: str,
    page: str,
) -> dict[str, Any]:
    context = _signed_in_context(request, settings, user, notice, error)
    if page == "uploads":
        context["uploads"] = [dict(row) for row in _user_uploads(settings.database_path, int(user["id"]))]
        context["max_mb"] = settings.max_upload_bytes // (1024 * 1024)
        return context

    summary = _user_upload_summary(settings.database_path, int(user["id"]))
    sessions = _user_active_sessions(settings.database_path, int(user["id"]), getattr(request.state, "session_id", None))
    data_export_requests = _user_data_export_requests(settings.database_path, int(user["id"]))
    context.update(
        {
            "uploads": range(summary["upload_count"]),  # The page only shows how many there are.
            "total_cases": summary["accepted_case_count"],
            "recent_uploads": summary["recent_uploads"],
            "active_session_count": len(sessions),
            "data_export_requests": data_export_requests,
            "pending_export_count": len(
                [
                    row
                    for row in data_export_requests
                    if str(row.get("status", "")).lower() in {"queued", "pending", "processing"}
                ]
            ),
        }
    )
    return context


def _signed_in_context(
    request: Request,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str,
    error: str,
) -> dict[str, Any]:
    """What the page frame needs. Everything else is loaded by the page that shows it."""
    return {
        "request": request,
        "notice": notice,
        "error": error,
        "current_user": user,
        "csrf_token": getattr(request.state, "csrf_token", ""),
        "admin_navigation_locked": bool(
            int(user.get("is_admin", 0)) == 1 and _user_requires_admin_mfa_setup(settings, int(user["id"]))
        ),
    }


def _render_dashboard(
    request: Request,
    templates: Jinja2Templates,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str = "",
    error: str = "",
    status_code: int = 200,
    page: str = "overview",
):
    template_map = {
        "overview": "dashboard.html",
        "uploads": "dashboard_uploads.html",
    }
    template_name = template_map.get(page)
    if template_name is None:
        raise ValueError(f"Unsupported dashboard page: {page}")

    context = _dashboard_context(request, settings, user, notice, error, page)
    return templates.TemplateResponse(request, template_name, context, status_code=status_code)


def _account_context(
    request: Request,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str,
    error: str,
    page: str,
) -> dict[str, Any]:
    context = _signed_in_context(request, settings, user, notice, error)
    user_id = int(user["id"])
    if page == "security":
        context["external_auth_providers"] = external_auth_provider_options(settings)
        context["linked_external_identities"] = external_identities_for_user(settings, user_id)
    elif page == "sessions":
        context["sessions"] = _user_active_sessions(
            settings.database_path, user_id, getattr(request.state, "session_id", None)
        )
    elif page == "clients":
        context["linked_client_identities"] = _user_linked_client_identities(settings.database_path, user_id)
    elif page == "privacy":
        context["data_export_requests"] = _user_data_export_requests(settings.database_path, user_id)
        context["data_export_cooldown_minutes"] = settings.data_export_cooldown_minutes
        context["email_exports_enabled"] = settings.outbound_email_enabled
    return context


def _render_account(
    request: Request,
    templates: Jinja2Templates,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str = "",
    error: str = "",
    status_code: int = 200,
    page: str = "security",
    active_action: str = "",
    action_values: dict[str, Any] | None = None,
    action_error: str = "",
):
    template_map = {
        "security": "account_security.html",
        "sessions": "account_sessions.html",
        "clients": "account_clients.html",
        "privacy": "account_privacy.html",
    }
    template_name = template_map.get(page)
    if template_name is None:
        raise ValueError(f"Unsupported account page: {page}")

    context = _account_context(request, settings, user, notice, error, page)
    context.update(
        active_action=active_action,
        action_values=dict(action_values or {}),
        action_error=action_error,
    )
    return templates.TemplateResponse(request, template_name, context, status_code=status_code)


def _admin_context(
    request: Request,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str,
    error: str,
    page: str,
) -> dict[str, Any]:
    context = _signed_in_context(request, settings, user, notice, error)
    if page == "overview":
        monitoring = _monitoring_snapshot(settings)
        totals = monitoring["totals"]
        context.update(
            {
                "monitoring": monitoring,
                "content_scrub_rules": _admin_content_scrub_rules(settings.database_path),
                "quarantine_summary": _quarantine_storage_summary(settings.quarantine_dir),
                # The page only shows how many entries the lists on the other pages have.
                "users": range(totals["users"]),
                "cases": range(_admin_case_count(settings.database_path)),
                "runs": range(min(totals["training_runs"], ADMIN_RUN_LIST_LIMIT)),
                "audit_logs": range(min(totals["audit_logs"], ADMIN_AUDIT_LOG_LIST_LIMIT)),
            }
        )
    elif page == "users":
        context["users"] = [dict(row) for row in _admin_users(settings.database_path)]
        context["access_policies"] = _access_policies(settings.database_path)
        context["outbound_email_enabled"] = settings.outbound_email_enabled
    elif page == "cases":
        context.update(_admin_cases_context(request, settings))
    elif page == "runs":
        context["runs"] = [dict(row) for row in _admin_runs(settings.database_path)]
    elif page == "system":
        context["audit_logs"] = [dict(row) for row in _admin_audit_logs(settings.database_path)]
    elif page == "scrub_rules":
        context["content_scrub_rules"] = _admin_content_scrub_rules(settings.database_path)
        context["content_scrub_rule_max_count"] = CONTENT_SCRUB_MAX_RULES
        context["content_scrub_pattern_max_length"] = CONTENT_SCRUB_PATTERN_MAX_LENGTH
    elif page == "analytics_metrics":
        context["monitoring"] = _monitoring_snapshot(settings)
    return context


def _admin_cases_context(request: Request, settings: TrainingHubSettings) -> dict[str, Any]:
    # Other routes show this page after an action. Their query parameters are not a filter.
    query = request.query_params if request.url.path == "/admin/cases" else {}
    filter_query = str(query.get("filter", "") or "").strip()
    sort_by, sort_dir = _normalize_admin_case_sort(
        str(query.get("sort_by", "") or "").strip(), str(query.get("sort_dir", "") or "").strip()
    )
    return {
        "cases": _admin_cases(settings.database_path, filter_query=filter_query, sort_by=sort_by, sort_dir=sort_dir),
        "case_filter_query": filter_query,
        "case_sort_by": sort_by,
        "case_sort_dir": sort_dir,
        "case_sort_links": {
            column: _admin_case_sort_link(filter_query, sort_by, sort_dir, column)
            for column in ("id", "case_id", "status", "label", "outcome", "updated", "mod_version")
        },
        "clear_case_filter_href": "/admin/cases?" + urlencode({"sort_by": sort_by, "sort_dir": sort_dir}),
    }


def _render_admin(
    request: Request,
    templates: Jinja2Templates,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str = "",
    error: str = "",
    status_code: int = 200,
    page: str = "overview",
    extra_context: dict[str, Any] | None = None,
):
    template_map = {
        "overview": "admin.html",
        "users": "admin_users.html",
        "cases": "admin_cases.html",
        "runs": "admin_runs.html",
        "system": "admin_system.html",
        "scrub_rules": "admin_scrub_rules.html",
        "analytics_statistics": "admin_analytics_statistics.html",
        "analytics_metrics": "admin_analytics_metrics.html",
    }
    template_name = template_map.get(page)
    if template_name is None:
        raise ValueError(f"Unsupported admin page: {page}")

    context = _admin_context(request, settings, user, notice, error, page)
    context.update(extra_context or {})
    return templates.TemplateResponse(request, template_name, context, status_code=status_code)
