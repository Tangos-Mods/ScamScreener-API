from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from fastapi import Request

from ..infra import db as sqlite3
from ..config.settings import TrainingHubSettings
from ..core.common import _address_group
from .security import _client_ip


logger = logging.getLogger(__name__)

# No rule counts over a window that is longer than this.
_KEEP_SECONDS = 2 * 60 * 60
_CLEANUP_INTERVAL_SECONDS = 60
_CLEANUP_BATCH_SIZE = 1000


class _DatabaseRateLimiter:
    """Counts requests per key in fixed time windows. The counters are shared by all processes of the hub."""

    def __init__(self, database_path: Path | str) -> None:
        self.database_path = database_path
        self._cleanup_lock = threading.Lock()
        self._next_cleanup = 0.0

    def allow(self, key: str, max_requests: int, window_seconds: int) -> tuple[bool, int]:
        """Count one request. Returns whether it is allowed, and otherwise after how many seconds to try again."""
        now = int(time.time())
        window = max(1, int(window_seconds))
        bucket_start = now - (now % window)
        self._delete_old_counters(now)

        # One statement on the primary key: reading first makes new clients that arrive together block
        # each other on MariaDB. The counter stops above the limit, so blocked requests cannot overflow it.
        if sqlite3.is_mariadb_target(self.database_path):
            on_conflict = "ON DUPLICATE KEY UPDATE count = LEAST(count + 1, ?), updated_at = VALUES(updated_at)"
        else:
            on_conflict = (
                "ON CONFLICT(bucket_key, bucket_start) "
                "DO UPDATE SET count = MIN(count + 1, ?), updated_at = excluded.updated_at"
            )

        def _count(connection) -> int:
            connection.execute(
                f"INSERT INTO rate_limit_hits (bucket_key, bucket_start, count, updated_at) VALUES (?, ?, 1, ?) {on_conflict}",
                (key, bucket_start, str(now), int(max_requests) + 1),
            )
            row = connection.execute(
                "SELECT count FROM rate_limit_hits WHERE bucket_key = ? AND bucket_start = ?", (key, bucket_start)
            ).fetchone()
            return int(row[0])

        if sqlite3.run_in_transaction(self.database_path, _count) <= int(max_requests):
            return True, 0
        return False, max(1, bucket_start + window - now)

    def _delete_old_counters(self, now: int) -> None:
        with self._cleanup_lock:
            if time.monotonic() < self._next_cleanup:
                return
            self._next_cleanup = time.monotonic() + _CLEANUP_INTERVAL_SECONDS
        try:
            # Deleting a range would also lock the counters of requests that are running right now.
            with sqlite3.connect(self.database_path) as connection:
                old_keys = connection.execute(
                    "SELECT bucket_key, bucket_start FROM rate_limit_hits WHERE bucket_start < ? LIMIT ?",
                    (now - _KEEP_SECONDS, _CLEANUP_BATCH_SIZE),
                ).fetchall()
            if old_keys:
                sqlite3.run_in_transaction(
                    self.database_path,
                    lambda connection: connection.executemany(
                        "DELETE FROM rate_limit_hits WHERE bucket_key = ? AND bucket_start = ?", old_keys
                    ),
                )
        except Exception:
            # Old rows do no harm. The request must not fail because of them.
            logger.warning("Old rate limit counters could not be deleted.", exc_info=True)


def _rate_limit_rule(
    method: str,
    path: str,
    settings: TrainingHubSettings,
) -> tuple[str, int, int] | None:
    normalized_method = method.upper()

    if normalized_method == "POST":
        if path == "/dashboard/upload":
            return "upload.submit", 12, 600
        if path == "/api/v1/client/uploads":
            return "upload.api-submit", 12, 600
        if path == "/api/v1/client/uploads/anonymous":
            return "upload.api-anonymous-submit", 12, 600
        if path == "/account/privacy/data-export/download":
            return "account.data-export", 6, 600
        if path == "/api/v1/client/auth/logout":
            return "auth.api-logout", 30, 600
        if path == "/admin/train":
            return "admin.train", 4, 600
        if path == "/admin/retention/run":
            return "admin.retention", 4, 600
        if path == "/admin/cases/rejected/delete":
            return "admin.case-rejected-delete", 4, 600
        if path == "/admin/backups/create":
            return "admin.backup-create", 4, 600
        if path == "/admin/backups/restore":
            return "admin.backup-restore", 2, 600
        if path.startswith("/admin/users/") and path.endswith("/admin"):
            return "admin.user-role", 30, 600
        if path == "/admin/users/access-policy":
            return "admin.user-access-policy", 20, 600
        if path.startswith("/admin/users/") and path.endswith("/delete"):
            return "admin.user-delete", 20, 600
        if path.startswith("/admin/cases/") and path.endswith("/delete"):
            return "admin.case-delete", 40, 600
        return None

    if normalized_method == "GET":
        if path.startswith("/auth/external/") and not path.endswith("/callback"):
            return "auth.external-start", 20, 300
        if path.startswith("/auth/external/") and path.endswith("/callback"):
            return "auth.external-callback", 20, 300
        if path.startswith("/account/confirm/external/"):
            return "auth.external-step-up-start", 20, 300
        if path.startswith("/dashboard/uploads/") and path.endswith("/download"):
            return "download.upload", settings.max_upload_downloads_per_minute_per_user, 60
        if path.startswith("/admin/runs/") and path.endswith("/bundle"):
            return "download.bundle", settings.max_bundle_downloads_per_minute_per_user, 60
        if path == "/admin/quarantine/bundle":
            return "download.quarantine-bundle", settings.max_bundle_downloads_per_minute_per_user, 60
    return None


def _rate_limit_identity(request: Request, settings: TrainingHubSettings) -> str:
    user = getattr(request.state, "user", None)
    if isinstance(user, dict) and "id" in user:
        try:
            return f"user:{int(user['id'])}"
        except (TypeError, ValueError):
            pass
    return f"ip:{_address_group(_client_ip(request, settings))}"

