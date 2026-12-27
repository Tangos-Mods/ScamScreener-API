from __future__ import annotations

import gzip
import logging
import lzma
import tarfile
import zlib
from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse
from starlette.background import BackgroundTask

from ..config.settings import TrainingHubSettings
from ..core.common import _format_file_size
from ..core.hub_core import (
    _create_audit_log,
    _create_backup_archive,
    _refresh_user,
    _render_admin,
    _restore_backup_archive,
    _validate_csrf_token,
)
from .public_utils import (
    ask_admin_to_confirm as _ask_admin_to_confirm,
    redirect_with_message as _redirect_with_message,
    request_meta as _request_meta,
    require_admin as _require_admin,
)

logger = logging.getLogger(__name__)


def register_admin_backup_routes(app: FastAPI, settings: TrainingHubSettings) -> None:
    @app.post("/admin/backups/create")
    async def admin_create_backup(request: Request, csrf_token: str = Form(...)):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        redirect = await run_in_threadpool(_ask_admin_to_confirm, request, settings, user, back="/admin/system")
        if redirect is not None:
            return redirect

        backup_result = await run_in_threadpool(_create_backup_archive, settings)
        source_ip, user_agent = _request_meta(request, settings)
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            actor_user_id=int(user["id"]),
            action="backup.created",
            target_type="backup",
            target_id=None,
            details=(
                f"Created backup {backup_result['backup_name']} "
                f"({int(backup_result.get('size_bytes', 0))} bytes)."
            ),
            source_ip=source_ip,
            user_agent=user_agent,
        )

        backup_path = Path(str(backup_result["backup_path"]))

        def _delete_backup_file() -> None:
            try:
                if backup_path.exists():
                    backup_path.unlink()
            except OSError:
                pass

        return FileResponse(
            backup_path,
            media_type="application/gzip",
            filename=str(backup_result["backup_name"]),
            background=BackgroundTask(_delete_backup_file),
        )

    @app.post("/admin/backups/restore", response_class=HTMLResponse)
    async def admin_restore_backup(
        request: Request,
        backup_file: UploadFile = File(...),
        csrf_token: str = Form(...),
    ):
        user, redirect = _require_admin(request)
        if redirect is not None:
            return redirect
        _validate_csrf_token(request, csrf_token)

        redirect = await run_in_threadpool(_ask_admin_to_confirm, request, settings, user, back="/admin/system")
        if redirect is not None:
            return redirect

        def _render_error(message: str, status_code: int) -> HTMLResponse:
            return _render_admin(
                request=request,
                templates=app.state.templates,
                settings=settings,
                user=user,
                error=message,
                status_code=status_code,
                page="system",
            )

        size_bytes = int(backup_file.size or 0)
        max_bytes = int(settings.backup_restore_max_bytes)
        if size_bytes > max_bytes:
            return await run_in_threadpool(_render_error, f"The file is bigger than the limit of {_format_file_size(max_bytes)}.", 413)
        if size_bytes == 0:
            return await run_in_threadpool(_render_error, "Uploaded backup file is empty.", 400)

        try:
            restore_result = await run_in_threadpool(
                _restore_backup_archive,
                settings,
                backup_file.file,
                keep_session_id=getattr(request.state, "session_id", None),
            )
        except ValueError as exception:
            logger.warning("Backup restore was refused: %s", exception)
            return await run_in_threadpool(_render_error, f"Backup restore failed: {exception}", 400)
        except (tarfile.TarError, EOFError, zlib.error, lzma.LZMAError, gzip.BadGzipFile):
            logger.warning("Backup restore was refused, because the file is not a readable archive.", exc_info=True)
            return await run_in_threadpool(
                _render_error, "Backup restore failed: The file is not a readable backup archive.", 400
            )
        except Exception:
            logger.exception("Backup restore failed.")
            return await run_in_threadpool(_render_error, "Backup restore failed due to an internal error.", 500)

        source_ip, user_agent = _request_meta(request, settings)
        actor = await run_in_threadpool(_refresh_user, settings.database_path, int(user["id"]))
        is_same_account = actor is not None and str(actor["username"]) == str(user["username"])
        await run_in_threadpool(
            _create_audit_log,
            settings.database_path,
            # The backup can have another account with this ID, or none.
            actor_user_id=int(user["id"]) if is_same_account else None,
            action="backup.restored",
            target_type="backup",
            target_id=None,
            details=f"Backup restored by {user['username']}. Rows: {restore_result['row_counts']}",
            source_ip=source_ip,
            user_agent=user_agent,
        )
        if not is_same_account:
            return _redirect_with_message(
                "/login", notice="The backup was restored. Your account is not in it, so please sign in again."
            )
        return _redirect_with_message("/admin/system", notice="The backup was restored.")


