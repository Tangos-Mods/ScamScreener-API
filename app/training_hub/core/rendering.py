from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from ..config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TrainingHubSettings
from .access_policies import _access_policies
from .admin_ops import (
    _admin_audit_logs,
    _admin_cases,
    _admin_runs,
    _admin_users,
    _normalize_admin_case_sort,
    _parse_admin_case_filter,
)
from .account_ops import _user_linked_client_identities
from .content_scrubbing import (
    CONTENT_SCRUB_MATCH_MODES,
    CONTENT_SCRUB_MAX_RULES,
    CONTENT_SCRUB_PATTERN_MAX_LENGTH,
    _admin_content_scrub_rules,
    _quarantine_storage_summary,
)
from .data_exports import _user_data_export_requests
from .mfa import _mfa_state, _user_requires_admin_mfa_setup
from .external_auth import external_auth_provider_options, external_identities_for_user
from .recovery import _monitoring_snapshot
from .session_auth import _user_active_sessions
from .training_data import _user_uploads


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


def _dashboard_context(
    request: Request,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str,
    error: str,
    active_action: str = "",
    action_values: dict[str, Any] | None = None,
    action_error: str = "",
) -> dict[str, Any]:
    uploads = [dict(row) for row in _user_uploads(settings.database_path, int(user["id"]))]
    total_cases = sum(int(row["case_count"]) for row in uploads if str(row.get("status", "")).lower() == "accepted")
    current_session_id = getattr(request.state, "session_id", None)
    sessions = _user_active_sessions(settings.database_path, int(user["id"]), current_session_id)
    data_export_requests = _user_data_export_requests(settings.database_path, int(user["id"]))
    linked_client_identities = _user_linked_client_identities(settings.database_path, int(user["id"]))
    admin_navigation_locked = bool(
        int(user.get("is_admin", 0)) == 1 and _user_requires_admin_mfa_setup(settings, int(user["id"]))
    )
    return {
        "request": request,
        "notice": notice,
        "error": error,
        "current_user": user,
        "csrf_token": getattr(request.state, "csrf_token", ""),
        "uploads": uploads,
        "recent_uploads": uploads[:5],
        "sessions": sessions,
        "data_export_requests": data_export_requests,
        "linked_client_identities": linked_client_identities,
        "linked_external_identities": external_identities_for_user(settings, int(user["id"])),
        "total_cases": total_cases,
        "max_mb": settings.max_upload_bytes // (1024 * 1024),
        "email_exports_enabled": settings.outbound_email_enabled,
        "data_export_cooldown_minutes": settings.data_export_cooldown_minutes,
        "active_session_count": len(sessions),
        "linked_client_identity_count": len(linked_client_identities),
        "admin_navigation_locked": admin_navigation_locked,
        "pending_export_count": len(
            [
                row
                for row in data_export_requests
                if str(row.get("status", "")).lower() in {"queued", "pending", "processing"}
            ]
        ),
        "active_action": str(active_action or ""),
        "action_values": dict(action_values or {}),
        "action_error": str(action_error or ""),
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
    active_action: str = "",
    action_values: dict[str, Any] | None = None,
    action_error: str = "",
    upload_result: dict[str, Any] | None = None,
):
    template_map = {
        "overview": "dashboard.html",
        "uploads": "dashboard_uploads.html",
    }
    template_name = template_map.get(page)
    if template_name is None:
        raise ValueError(f"Unsupported dashboard page: {page}")

    context = _dashboard_context(
        request,
        settings,
        user,
        notice,
        error,
        active_action=active_action,
        action_values=action_values,
        action_error=action_error,
    )
    context["dashboard_page"] = page
    context["upload_result"] = upload_result
    return templates.TemplateResponse(request, template_name, context, status_code=status_code)


def _account_context(
    request: Request,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str,
    error: str,
    backup_codes: list[str] | None = None,
    pending_totp: dict[str, Any] | None = None,
    active_action: str = "",
    action_values: dict[str, Any] | None = None,
    action_error: str = "",
) -> dict[str, Any]:
    mfa_state = _mfa_state(settings, int(user["id"]))
    context = _dashboard_context(
        request,
        settings,
        user,
        notice,
        error,
        active_action=active_action,
        action_values=action_values,
        action_error=action_error,
    )
    context.update(
        {
            "mfa_state": mfa_state,
            "generated_backup_codes": list(backup_codes or []),
            "pending_totp_enrollment": dict(pending_totp or {}),
            "external_auth_enabled": settings.external_auth_enabled,
            "external_auth_providers": external_auth_provider_options(settings),
            "admin_navigation_locked": bool(int(user.get("is_admin", 0)) == 1 and mfa_state.get("admin_setup_required")),
        }
    )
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
    backup_codes: list[str] | None = None,
    pending_totp: dict[str, Any] | None = None,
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

    context = _account_context(
        request,
        settings,
        user,
        notice,
        error,
        backup_codes=backup_codes,
        pending_totp=pending_totp,
        active_action=active_action,
        action_values=action_values,
        action_error=action_error,
    )
    context["account_page"] = page
    return templates.TemplateResponse(request, template_name, context, status_code=status_code)


def _admin_context(
    request: Request,
    settings: TrainingHubSettings,
    user: dict[str, Any],
    notice: str,
    error: str,
) -> dict[str, Any]:
    access_policies = _access_policies(settings.database_path)
    query = request.query_params if request.url.path == "/admin/cases" else {}
    case_filter_query = " ".join(
        [f"{key}:{query[key]}" for key in ("status", "label") if query.get(key)] + [query.get("filter", "")]
    )
    case_sort_by, case_sort_dir = _normalize_admin_case_sort(query.get("sort_by", ""), query.get("sort_dir", ""))
    users = [dict(row) for row in _admin_users(settings.database_path)]
    cases = [
        dict(row)
        for row in _admin_cases(
            settings.database_path,
            filter_query=case_filter_query,
            sort_by=case_sort_by,
            sort_dir=case_sort_dir,
        )
    ]
    runs = [dict(row) for row in _admin_runs(settings.database_path)]
    audit_logs = [dict(row) for row in _admin_audit_logs(settings.database_path)]
    content_scrub_rules = _admin_content_scrub_rules(settings.database_path)
    quarantine_summary = _quarantine_storage_summary(settings.quarantine_dir)
    admin_navigation_locked = bool(
        int(user.get("is_admin", 0)) == 1 and _user_requires_admin_mfa_setup(settings, int(user["id"]))
    )
    return {
        "request": request,
        "notice": notice,
        "error": error,
        "current_user": user,
        "csrf_token": getattr(request.state, "csrf_token", ""),
        "outbound_email_enabled": settings.outbound_email_enabled,
        "access_policies": access_policies,
        "case_filter": _parse_admin_case_filter(case_filter_query),
        "case_sort_by": case_sort_by,
        "case_sort_dir": case_sort_dir,
        "monitoring": _monitoring_snapshot(settings),
        "users": users,
        "cases": cases,
        "runs": runs,
        "audit_logs": audit_logs,
        "recent_users": users[:6],
        "recent_cases": cases[:8],
        "recent_runs": runs[:6],
        "recent_audit_logs": audit_logs[:8],
        "content_scrub_rules": content_scrub_rules,
        "quarantine_summary": quarantine_summary,
        "content_scrub_match_modes": CONTENT_SCRUB_MATCH_MODES,
        "content_scrub_rule_max_count": CONTENT_SCRUB_MAX_RULES,
        "content_scrub_pattern_max_length": CONTENT_SCRUB_PATTERN_MAX_LENGTH,
        "admin_navigation_locked": admin_navigation_locked,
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

    context = _admin_context(request, settings, user, notice, error)
    context["admin_page"] = page
    return templates.TemplateResponse(request, template_name, context, status_code=status_code)
