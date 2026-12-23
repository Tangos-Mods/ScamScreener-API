from __future__ import annotations

import logging
import os
import shutil
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..infra import db as sqlite3
from ..config.settings import TrainingHubSettings
from .account_ops import _delete_paths, _delete_upload_rows, _unreferenced_bundle_paths
from .admin_ops import _clear_restored_case_content, _insert_audit_log
from .common import _now_utc_iso, _parse_utc_iso
from .stored_files import _delete_orphaned_payload_files, _delete_unreferenced_payload_files

logger = logging.getLogger(__name__)

_PROCESS_STARTED_AT = datetime.now(timezone.utc)
_UPLOAD_BATCH_SIZE = 200


def _format_bytes(value: int) -> str:
    size = max(0, int(value))
    units = ("B", "KB", "MB", "GB", "TB")
    scaled = float(size)
    unit = units[0]
    for candidate in units:
        unit = candidate
        if scaled < 1024.0 or candidate == units[-1]:
            break
        scaled /= 1024.0
    if unit == "B":
        return f"{int(scaled)} {unit}"
    return f"{scaled:.2f} {unit}"


def _format_duration(seconds: int) -> str:
    remaining = max(0, int(seconds))
    days, remaining = divmod(remaining, 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes, remaining = divmod(remaining, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{remaining}s")
    return " ".join(parts)


def _safe_file_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _pathify(value: Any) -> Path:
    return Path(str(value)).expanduser()


def _database_storage_metadata(settings: TrainingHubSettings) -> dict[str, Any]:
    database_target = settings.database_path
    if isinstance(database_target, str):
        parsed = urlsplit(database_target.strip())
        scheme = (parsed.scheme or "database").lower()
        host = parsed.hostname or "configured-host"
        port = f":{parsed.port}" if parsed.port else ""
        database_name = parsed.path.lstrip("/") or "configured-db"
        return {
            "database_exists": True,
            "database_mode": "remote",
            "database_location": f"{scheme}://{host}{port}/{database_name}",
            "database_size_bytes": 0,
            "database_size_display": "Remote",
        }

    database_path = _pathify(database_target)
    database_exists = database_path.exists()
    database_size_bytes = _safe_file_size(database_path) if database_exists else 0
    return {
        "database_exists": database_exists,
        "database_mode": "local",
        "database_location": str(database_path),
        "database_size_bytes": database_size_bytes,
        "database_size_display": _format_bytes(database_size_bytes),
    }


def _operational_metrics(settings: TrainingHubSettings, now: datetime) -> dict[str, Any]:
    storage_dir = _pathify(settings.storage_dir)
    uploads_dir = _pathify(settings.uploads_dir)
    bundles_dir = _pathify(settings.bundles_dir)
    backups_dir = _pathify(settings.backups_dir)
    storage_probe_path = storage_dir if storage_dir.exists() else storage_dir.parent
    disk_total = 0
    disk_free = 0
    try:
        disk_usage = shutil.disk_usage(storage_probe_path)
        disk_total = int(disk_usage.total)
        disk_free = int(disk_usage.free)
    except OSError:
        disk_total = 0
        disk_free = 0

    cpu_count = max(1, int(os.cpu_count() or 1))
    load_available = False
    load_1m = 0.0
    load_5m = 0.0
    load_15m = 0.0
    load_ratio_1m = 0.0
    try:
        raw_load_1m, raw_load_5m, raw_load_15m = os.getloadavg()
        load_1m = float(raw_load_1m)
        load_5m = float(raw_load_5m)
        load_15m = float(raw_load_15m)
        load_ratio_1m = load_1m / cpu_count
        load_available = True
    except (AttributeError, OSError):
        pass

    uptime_seconds = int(max(0.0, (now - _PROCESS_STARTED_AT).total_seconds()))
    database_storage = _database_storage_metadata(settings)

    return {
        "process": {
            "pid": os.getpid(),
            "started_at": _PROCESS_STARTED_AT.isoformat().replace("+00:00", "Z"),
            "uptime_seconds": uptime_seconds,
            "uptime_display": _format_duration(uptime_seconds),
            "active_threads": threading.active_count(),
        },
        "host": {
            "cpu_count": cpu_count,
            "load_available": load_available,
            "load_1m": load_1m,
            "load_5m": load_5m,
            "load_15m": load_15m,
            "load_1m_percent": load_ratio_1m * 100.0,
        },
        "storage": {
            "database_exists": database_storage["database_exists"],
            "database_mode": database_storage["database_mode"],
            "database_path": database_storage["database_location"],
            "database_size_bytes": database_storage["database_size_bytes"],
            "database_size_display": database_storage["database_size_display"],
            "storage_probe_path": str(storage_probe_path),
            "disk_total_bytes": disk_total,
            "disk_total_display": _format_bytes(disk_total),
            "disk_free_bytes": disk_free,
            "disk_free_display": _format_bytes(disk_free),
            "uploads_dir": str(uploads_dir),
            "bundles_dir": str(bundles_dir),
            "backups_dir": str(backups_dir),
        },
        "endpoints": {
            "health_path": "/api/v1/health",
            "metrics_path": "/api/v1/metrics",
        },
    }


class RetentionCleanupError(RuntimeError):
    """At least one cleanup step failed. All other steps ran, and their results are in ``summary``."""

    def __init__(self, failed_steps: list[str], summary: dict[str, int]) -> None:
        super().__init__(f"Retention cleanup failed for: {', '.join(failed_steps)}.")
        self.failed_steps = failed_steps
        self.summary = summary


def _run_retention_cleanup(settings: TrainingHubSettings) -> dict[str, int]:
    """Delete everything that is older than its retention period.

    Each step commits on its own, so one that fails neither undoes nor blocks the others. It is logged and
    reported at the end through ``RetentionCleanupError``.
    """
    now = datetime.now(timezone.utc)

    def _cutoff(days: int) -> datetime:
        return now - timedelta(days=int(days))

    def _delete_before(table: str, condition: str, cutoff: datetime) -> int:
        cutoff_iso = cutoff.isoformat().replace("+00:00", "Z")
        return sqlite3.run_in_transaction(
            settings.database_path,
            lambda connection: int(
                connection.execute(
                    f"DELETE FROM {table} WHERE {condition}", (cutoff_iso,) * condition.count("?")
                ).rowcount
                or 0
            ),
        )

    expiring_token = "expires_at < ? OR (consumed_at IS NOT NULL AND consumed_at < ?) OR created_at < ?"
    token_cutoff = _cutoff(settings.retention_password_reset_days)
    audit_cutoff = _cutoff(settings.retention_audit_logs_days)
    uploads_cutoff = _cutoff(settings.retention_uploads_days)
    rate_limit_cutoff = int(_cutoff(settings.retention_rate_limit_days).timestamp())
    steps: dict[str, Callable[[], int]] = {
        "sessions": lambda: _delete_before(
            "sessions",
            "(revoked_at IS NOT NULL AND revoked_at < ?) OR (revoked_at IS NULL AND expires_at < ?)",
            _cutoff(settings.retention_sessions_days),
        ),
        "password_reset_tokens": lambda: _delete_before("password_reset_tokens", expiring_token, token_cutoff),
        "admin_mfa_challenges": lambda: _delete_before("admin_mfa_challenges", expiring_token, token_cutoff),
        "auth_flow_tokens": lambda: _delete_before("auth_flow_tokens", expiring_token, token_cutoff),
        "external_auth_states": lambda: _delete_before("external_auth_states", "expires_at < ?", token_cutoff),
        # The request log holds an address and an IP, so it follows the audit log.
        "data_export_requests": lambda: _delete_before(
            "data_export_requests", "status NOT IN ('pending', 'processing') AND created_at < ?", audit_cutoff
        ),
        "audit_logs": lambda: _delete_before("audit_logs", "created_at < ?", audit_cutoff),
        "uploads": lambda: _delete_expired_uploads(settings, uploads_cutoff),
        "restored_case_content": lambda: _clear_restored_case_content(settings.database_path),
        "orphaned_files": lambda: _delete_orphaned_payload_files(settings, uploads_cutoff.timestamp()),
        "bundles": lambda: _delete_expired_bundles(settings, _cutoff(settings.retention_bundles_days)),
        "backups": lambda: _delete_expired_backups(settings, _cutoff(settings.retention_backups_days)),
        "rate_limit_hits": lambda: sqlite3.run_in_transaction(
            settings.database_path,
            lambda connection: int(
                connection.execute("DELETE FROM rate_limit_hits WHERE bucket_start < ?", (rate_limit_cutoff,)).rowcount
                or 0
            ),
        ),
    }

    summary: dict[str, int] = {}
    failed_steps: list[str] = []
    for name, step in steps.items():
        summary[name] = 0
        try:
            summary[name] = step()
        except Exception:
            logger.exception("Retention cleanup step %s failed.", name)
            failed_steps.append(name)
    if failed_steps:
        raise RetentionCleanupError(failed_steps, summary)
    return summary


def _delete_expired_uploads(settings: TrainingHubSettings, cutoff: datetime) -> int:
    cutoff_iso = cutoff.isoformat().replace("+00:00", "Z")

    def _delete_batch(connection) -> tuple[int, set[str]]:
        rows = connection.execute(
            "SELECT id, payload_sha256 FROM uploads WHERE created_at < ? ORDER BY id ASC LIMIT ?",
            (cutoff_iso, _UPLOAD_BATCH_SIZE),
        ).fetchall()
        return len(rows), _delete_upload_rows(connection, list(rows)) if rows else set()

    removed = 0
    while True:
        batch_size, payload_hashes = sqlite3.run_in_transaction(
            settings.database_path, _delete_batch, retry_lost_races=True
        )
        # Only after the commit: a failed transaction must not leave uploads without their file.
        _delete_unreferenced_payload_files(settings, payload_hashes)
        removed += batch_size
        if batch_size < _UPLOAD_BATCH_SIZE:
            return removed


def _delete_expired_bundles(settings: TrainingHubSettings, cutoff: datetime) -> int:
    cutoff_iso = cutoff.isoformat().replace("+00:00", "Z")

    def _delete(connection) -> tuple[int, list[Path]]:
        rows = connection.execute("SELECT id, bundle_path FROM training_runs WHERE created_at < ?", (cutoff_iso,)).fetchall()
        for row in rows:
            connection.execute("DELETE FROM training_runs WHERE id = ?", (int(row["id"]),))
        paths = _unreferenced_bundle_paths(connection, settings, [str(row["bundle_path"] or "") for row in rows])
        return len(rows), paths

    removed, bundle_paths = sqlite3.run_in_transaction(settings.database_path, _delete)
    _delete_paths(bundle_paths)
    return removed


def _delete_expired_backups(settings: TrainingHubSettings, cutoff: datetime) -> int:
    """Delete old archives, and the working folders that an interrupted backup or restore left behind."""
    removed = 0
    if not settings.backups_dir.exists():
        return removed
    for path in settings.backups_dir.iterdir():
        try:
            if path.stat().st_mtime >= cutoff.timestamp():
                continue
            if path.is_file() and path.name.startswith(("training-hub-backup-", "restore-")) and path.name.endswith(".tar.gz"):
                path.unlink()
            elif path.is_dir() and not path.is_symlink() and path.name.startswith(("backup-build-", "backup-restore-")):
                shutil.rmtree(path)
            else:
                continue
            removed += 1
        except FileNotFoundError:
            continue
        except OSError:
            logger.exception("Failed to delete expired backup %s.", path)
    return removed


def _training_case_statistics(
    connection: sqlite3.Connection,
    now: datetime,
    total_cases: int,
) -> dict[str, float | int]:
    today_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    last_7_days_start = today_start - timedelta(days=6)
    today_start_iso = today_start.isoformat().replace("+00:00", "Z")
    last_7_days_start_iso = last_7_days_start.isoformat().replace("+00:00", "Z")

    cases_today = int(
        connection.execute(
            "SELECT COUNT(*) FROM training_cases WHERE created_at >= ?",
            (today_start_iso,),
        ).fetchone()[0]
    )
    cases_last_7_days = int(
        connection.execute(
            "SELECT COUNT(*) FROM training_cases WHERE created_at >= ?",
            (last_7_days_start_iso,),
        ).fetchone()[0]
    )
    oldest_case_row = connection.execute(
        """
        SELECT created_at
        FROM training_cases
        WHERE created_at IS NOT NULL AND created_at != ''
        ORDER BY created_at ASC
        LIMIT 1
        """
    ).fetchone()

    recording_days = 0
    daily_average = 0.0
    if oldest_case_row is not None:
        try:
            oldest_case_date = _parse_utc_iso(str(oldest_case_row[0])).date()
        except (TypeError, ValueError):
            oldest_case_date = None
        if oldest_case_date is not None:
            recording_days = max(1, (now.date() - oldest_case_date).days + 1)
            daily_average = total_cases / recording_days

    return {
        "today": cases_today,
        "last_7_days": cases_last_7_days,
        "recording_days": recording_days,
        "daily_average": daily_average,
    }


def _monitoring_snapshot(settings: TrainingHubSettings) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    since_iso = (
        now - timedelta(minutes=max(1, int(settings.security_alert_window_minutes)))
    ).isoformat().replace("+00:00", "Z")
    operational_metrics = _operational_metrics(settings, now)

    with sqlite3.connect(settings.database_path) as connection:
        users = int(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        uploads = int(connection.execute("SELECT COUNT(*) FROM uploads").fetchone()[0])
        cases_by_status = {
            str(row[0]): int(row[1])
            for row in connection.execute("SELECT status, COUNT(*) FROM training_cases GROUP BY status").fetchall()
        }
        cases = sum(cases_by_status.values())
        approved_cases = cases_by_status.get("approved", 0)
        rejected_cases = cases_by_status.get("rejected", 0)
        runs = int(connection.execute("SELECT COUNT(*) FROM training_runs").fetchone()[0])
        audits = int(connection.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0])
        case_statistics = _training_case_statistics(connection, now, cases)

        login_failed = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM audit_logs
                WHERE action = 'auth.login.failed' AND created_at >= ?
                """,
                (since_iso,),
            ).fetchone()[0]
        )
        login_locked = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM audit_logs
                WHERE action = 'auth.login.locked' AND created_at >= ?
                """,
                (since_iso,),
            ).fetchone()[0]
        )
        mfa_failed = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM audit_logs
                WHERE action = 'auth.mfa.failed' AND created_at >= ?
                """,
                (since_iso,),
            ).fetchone()[0]
        )
        password_reset_requested = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM audit_logs
                WHERE action = 'auth.password.reset.requested' AND created_at >= ?
                """,
                (since_iso,),
            ).fetchone()[0]
        )

    login_events = login_failed + login_locked
    alerts = {
        "failed_login_spike": int(login_events >= int(settings.security_alert_failed_login_threshold)),
        "mfa_failed_spike": int(mfa_failed >= int(settings.security_alert_mfa_failed_threshold)),
        "password_reset_spike": int(
            password_reset_requested >= int(settings.security_alert_password_reset_threshold)
        ),
    }
    return {
        "window_minutes": int(settings.security_alert_window_minutes),
        "totals": {
            "users": users,
            "uploads": uploads,
            "training_cases": cases,
            "training_cases_approved": approved_cases,
            "training_cases_rejected": rejected_cases,
            "training_runs": runs,
            "audit_logs": audits,
        },
        "case_statistics": case_statistics,
        "operational": operational_metrics,
        "events": {
            "login_failed": login_failed,
            "login_locked": login_locked,
            "login_failures_total": login_events,
            "mfa_failed": mfa_failed,
            "password_reset_requested": password_reset_requested,
            "password_resets_total": password_reset_requested,
        },
        "alerts": alerts,
    }


def _record_failed_sign_in(settings: TrainingHubSettings, *, details: str, source_ip: str, user_agent: str) -> None:
    """Write a refused sign-in to the audit log and raise an alert when one address collects too many.

    Anybody can cause these entries. Once the alert is raised, more of them would say nothing new, so
    each address gets only as many as the alert needs.
    """
    threshold = int(settings.security_alert_failed_login_threshold)
    window_start = datetime.now(timezone.utc) - timedelta(minutes=max(1, int(settings.security_alert_window_minutes)))
    normalized_ip = (source_ip or "").strip()[:80]
    with sqlite3.connect(settings.database_path) as connection:
        recorded = int(
            connection.execute(
                "SELECT COUNT(*) FROM audit_logs WHERE action = ? AND source_ip = ? AND created_at >= ?",
                ("auth.login.failed", normalized_ip, window_start.isoformat().replace("+00:00", "Z")),
            ).fetchone()[0]
        )
        if recorded >= max(1, threshold):
            return
        _insert_audit_log(
            connection,
            actor_user_id=None,
            action="auth.login.failed",
            target_type="user",
            target_id=None,
            details=details,
            source_ip=normalized_ip,
            user_agent=user_agent,
        )
        connection.commit()
    _maybe_raise_security_alert(
        settings,
        actor_user_id=None,
        source_ip=normalized_ip,
        signal_action="auth.login.failed",
        threshold=threshold,
    )


def _maybe_raise_security_alert(
    settings: TrainingHubSettings,
    actor_user_id: int | None,
    source_ip: str,
    signal_action: str,
    threshold: int,
) -> dict[str, Any]:
    normalized_ip = (source_ip or "").strip()
    normalized_signal = (signal_action or "").strip()
    if not normalized_ip or not normalized_signal or int(threshold) <= 0:
        return {"triggered": False, "count": 0}

    now = datetime.now(timezone.utc)
    window_since = (
        now - timedelta(minutes=max(1, int(settings.security_alert_window_minutes)))
    ).isoformat().replace("+00:00", "Z")
    cooldown_since = (
        now - timedelta(minutes=max(1, int(settings.security_alert_cooldown_minutes)))
    ).isoformat().replace("+00:00", "Z")

    with sqlite3.connect(settings.database_path) as connection:
        signal_count = int(
            connection.execute(
                """
                SELECT COUNT(*)
                FROM audit_logs
                WHERE action = ? AND source_ip = ? AND created_at >= ?
                """,
                (normalized_signal, normalized_ip, window_since),
            ).fetchone()[0]
        )
        if signal_count < int(threshold):
            return {"triggered": False, "count": signal_count}

        dedupe_key = f"signal={normalized_signal};ip={normalized_ip};"
        existing = connection.execute(
            """
            SELECT id
            FROM audit_logs
            WHERE action = 'security.alert.raised'
              AND source_ip = ?
              AND created_at >= ?
              AND details LIKE ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (normalized_ip, cooldown_since, f"{dedupe_key}%"),
        ).fetchone()
        if existing is not None:
            return {"triggered": False, "count": signal_count}

        details = (
            f"{dedupe_key}count={signal_count};"
            f"threshold={int(threshold)};"
            f"window_minutes={int(settings.security_alert_window_minutes)}"
        )
        connection.execute(
            """
            INSERT INTO audit_logs (created_at, actor_user_id, action, target_type, target_id, details, source_ip, user_agent)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now_utc_iso(),
                None if actor_user_id is None else int(actor_user_id),
                "security.alert.raised",
                "auth_signal",
                None,
                details,
                normalized_ip[:80],
                "system-alert",
            ),
        )
        connection.commit()
    return {"triggered": True, "count": signal_count}
