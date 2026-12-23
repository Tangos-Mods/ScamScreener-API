from __future__ import annotations

import hashlib
from pathlib import Path


def asset_version(base_dir: Path) -> str:
    """Goes into the links to styles and scripts, so browsers never mix an old file with a new page."""
    digest = hashlib.sha256()
    for path in sorted([*(base_dir / "css").glob("*.css"), *(base_dir / "js").glob("*.js")]):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]
