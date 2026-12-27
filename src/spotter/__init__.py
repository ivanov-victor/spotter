"""Spotter package metadata.

Keep this module free of third-party imports so `spotter.cli` stays strictly stdlib-only.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

__version__ = "0.1.0"


def ensure_private_home(home: Path) -> Path:
    """Ensure Spotter home is a real directory owned by the current user with mode 0700."""
    try:
        linfo = os.lstat(home)
    except FileNotFoundError:
        home.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(home, 0o700)
        except FileExistsError:
            pass
    else:
        if stat.S_ISLNK(linfo.st_mode):
            raise OSError(
                f"Spotter home directory cannot be a symlink: {home}. "
                "Use a dedicated private directory or set SPOTTER_HOME."
            )
        if not stat.S_ISDIR(linfo.st_mode):
            raise OSError(
                f"Spotter home path must be a directory: {home}. "
                "Use a dedicated private directory or set SPOTTER_HOME."
            )

    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(
                f"Spotter home path must be a directory: {home}. "
                "Use a dedicated private directory or set SPOTTER_HOME."
            )
        if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
            raise OSError(
                f"Spotter home directory must be owned by the current user: {home}. "
                "Use a dedicated private directory or set SPOTTER_HOME."
            )
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return home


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
