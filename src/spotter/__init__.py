"""Spotter package metadata.

Keep this module free of third-party imports so `spotter.cli` stays strictly stdlib-only.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

__version__ = "0.1.0"


def compute_code_hash() -> str:
    """Compute a deterministic hash over Spotter's Python sources and bundled assets."""
    pkg_dir = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    candidates: list[Path] = sorted(pkg_dir.glob("*.py"))
    assets_dir = pkg_dir / "assets"
    if assets_dir.is_dir():
        candidates.extend(sorted(p for p in assets_dir.iterdir() if p.is_file()))
    for path in candidates:
        rel = path.relative_to(pkg_dir).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<unreadable>")
        digest.update(b"\x00")
    return digest.hexdigest()[:16]
