from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.templating import Jinja2Templates

from ..config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TrainingHubSettings
from ..infra import db as sqlite3
from .access_policies import _access_policies, _effective_registration_mode
from .admin_ops import (
    _admin_audit_logs,
    _admin_cases,
    _admin_runs,
    _admin_users,
    _normalize_admin_case_sort,
    _parse_admin_case_filter,
    _row_count,
)
from .account_ops import _user_linked_client_identities
from .content_scrubbing import (
    CONTENT_SCRUB_MATCH_MODES,
    CONTENT_SCRUB_MAX_RULES,
    CONTENT_SCRUB_PATTERN_MAX_LENGTH,
    _admin_content_scrub_rules,
    _quarantine_storage_summary,
)
from .external_auth import (
    external_auth_provider_display_name,
    external_auth_provider_options,
    external_identities_for_user,
)
from .recovery_retention import _monitoring_snapshot, _operational_metrics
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
        "sign_in_providers": " or ".join(
            external_auth_provider_display_name(option["name"]) for option in external_auth_provider_options(settings)
        )
        or "sign-in provider",
        "session_cookie_name": SESSION_COOKIE_NAME,
        "csrf_cookie_name": CSRF_COOKIE_NAME,
        "retention_sessions_days": settings.retention_sessions_days,
        "retention_ip_days": settings.retention_ip_days,
        "retention_every_hours": (
            -(-settings.retention_auto_interval_minutes // 60) if settings.retention_auto_enabled else 0
        ),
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
    page: str,
) -> dict[str, Any]:
    context = _signed_in_context(request, settings, user, notice, error)
    context["max_upload_bytes"] = settings.max_upload_bytes
    user_id = int(user["id"])
    summary = _user_upload_summary(settings.database_path, user_id)
    context["upload_count"] = summary["upload_count"]
    context["total_cases"] = summary["accepted_case_count"]
    if page == "uploads":
        context["uploads"] = [dict(row) for row in _user_uploads(settings.database_path, user_id)]
        return context

    context.update(
        recent_uploads=summary["recent_uploads"],
        active_session_count=len(_user_active_sessions(settings.database_path, user_id, None)),
        linked_external_identities=external_identities_for_user(settings, user_id),
        linked_client_identity_count=len(_user_linked_client_identities(settings.database_path, user_id)),
        admin_sign_ins=_latest_admin_sign_ins(settings.database_path) if int(user["is_admin"]) == 1 else [],
    )
    return context


def _latest_admin_sign_ins(database_path: Path | str) -> list[dict[str, Any]]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT a.created_at, u.username
            FROM audit_logs a
            JOIN users u ON u.id = a.actor_user_id
            WHERE a.action = 'auth.external.login.success' AND u.is_admin = 1
            ORDER BY a.id DESC
            LIMIT 3
            """
        ).fetchall()
    return [dict(row.items()) for row in rows]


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
    upload_result: dict[str, Any] | None = None,
):
    template_map = {
        "overview": "dashboard.html",
        "uploads": "dashboard_uploads.html",
    }
    template_name = template_map.get(page)
    if template_name is None:
        raise ValueError(f"Unsupported dashboard page: {page}")

    context = _dashboard_context(request, settings, user, notice, error, page)
    context["upload_result"] = upload_result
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
    context["linked_external_identities"] = external_identities_for_user(settings, user_id)
    if page == "security":
        context["external_auth_providers"] = external_auth_provider_options(settings)
    elif page == "sessions":
        context["sessions"] = _user_active_sessions(
            settings.database_path, user_id, getattr(request.state, "session_id", None)
        )
    elif page == "clients":
        context["linked_client_identities"] = _user_linked_client_identities(settings.database_path, user_id)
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
    data_export_ready: bool = False,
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
        data_export_ready=data_export_ready,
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
        context["monitoring"] = _monitoring_snapshot(settings)
        context["content_scrub_rules"] = _admin_content_scrub_rules(settings.database_path)
        context["quarantine_summary"] = _quarantine_storage_summary(settings.quarantine_dir)
    elif page == "users":
        context["users"] = [dict(row) for row in _admin_users(settings.database_path)]
        context["access_policies"] = _access_policies(settings)
        context["signup_closed_by_server"] = _effective_registration_mode(settings.registration_mode, {}) != "open"
    elif page == "cases":
        context.update(_admin_cases_context(request, settings))
    elif page == "runs":
        context["runs"] = [dict(row) for row in _admin_runs(settings.database_path)]
        context["run_count"] = _row_count(settings.database_path, "training_runs")
    elif page == "system":
        context["audit_logs"] = [dict(row) for row in _admin_audit_logs(settings.database_path)]
        context["audit_log_count"] = _row_count(settings.database_path, "audit_logs")
        context["server"] = _operational_metrics(settings, datetime.now(timezone.utc))
    elif page == "scrub_rules":
        context["content_scrub_rules"] = _admin_content_scrub_rules(settings.database_path)
        context["content_scrub_match_modes"] = CONTENT_SCRUB_MATCH_MODES
        context["content_scrub_rule_max_count"] = CONTENT_SCRUB_MAX_RULES
        context["content_scrub_pattern_max_length"] = CONTENT_SCRUB_PATTERN_MAX_LENGTH
        context["quarantine_summary"] = _quarantine_storage_summary(settings.quarantine_dir)
        context["new_rule"] = {"pattern_text": "", "match_mode": "contains", "use_regex": False, "error": ""}
    elif page in {"analytics_statistics", "analytics_metrics"}:
        context["monitoring"] = _monitoring_snapshot(settings)
    return context


def _case_list_query(request: Request) -> str:
    """Filter and order of the case list. A case keeps them in its address, so the way back leads to the same list."""
    query = request.query_params
    return urlencode({key: query[key] for key in ("status", "label", "filter", "sort_by", "sort_dir") if query.get(key)})


def _admin_cases_context(request: Request, settings: TrainingHubSettings) -> dict[str, Any]:
    query = request.query_params
    filter_query = " ".join(
        [f"{key}:{query[key]}" for key in ("status", "label") if query.get(key)] + [query.get("filter", "")]
    )
    sort_by, sort_dir = _normalize_admin_case_sort(query.get("sort_by", ""), query.get("sort_dir", ""))
    cases, case_total = _admin_cases(
        settings.database_path, filter_query=filter_query, sort_by=sort_by, sort_dir=sort_dir
    )
    return {
        "cases": cases,
        "case_total": case_total,
        "list_query": _case_list_query(request),
        "case_filter": _parse_admin_case_filter(filter_query),
        "case_sort_by": sort_by,
        "case_sort_dir": sort_dir,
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
