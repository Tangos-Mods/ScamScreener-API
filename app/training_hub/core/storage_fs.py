from __future__ import annotations

import shutil
from contextlib import suppress
from pathlib import Path

from ..config.settings import TrainingHubSettings

def _ensure_storage(settings: TrainingHubSettings) -> None:
    for directory in (
        settings.storage_dir,
        settings.uploads_dir,
        settings.bundles_dir,
        settings.quarantine_dir,
        settings.backups_dir,
    ):
        _create_private_directory(directory)


def _create_private_directory(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with suppress(OSError, PermissionError):
        directory.chmod(0o700)


def _temp_dir(settings: TrainingHubSettings) -> Path:
    """Directory for the large temporary files of the hub, on the data volume like the backups."""
    directory = settings.storage_dir / "tmp"
    _create_private_directory(directory)
    return directory


def _clear_temp_dir(settings: TrainingHubSettings) -> None:
    """Remove what a killed process left behind. Only call it before the hub serves requests."""
    shutil.rmtree(settings.storage_dir / "tmp", ignore_errors=True)
