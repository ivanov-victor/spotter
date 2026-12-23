"""Install and maintain the shared agent skill without starting the daemon."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import stat
import sys
from importlib.resources import files
from pathlib import Path

_SOURCE = "ivanov-victor/spotter"
_NAME = "SKILL.md"
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


def _bundled_skill() -> bytes:
    return files("spotter").joinpath("skills", "spotter", _NAME).read_bytes()


def _load_state(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as stream:
        state = json.load(stream)
    if not isinstance(state, dict) or not isinstance(state.get("enabled"), bool):
        raise TypeError(f"Invalid skill settings in {path}")
    return state


def _save_state(path: Path, state: dict) -> None:
    tmp = path.with_name(f".skill-{secrets.token_hex(8)}")
    with tmp.open("x", encoding="utf-8") as stream:
        try:
            json.dump(state, stream)
            stream.flush()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino]


def _snapshot(directory: int, target: Path, temporary: str | None = None) -> dict:
    # Check the opened directory and the name that the agents will actually read.
    folder = os.fstat(directory)
    expected = {_NAME} if temporary is None else {_NAME, temporary}
    if (
        not os.path.samestat(folder, target.parent.lstat())
        or set(os.listdir(directory)) != expected
    ):
        raise ValueError(f"Unexpected skill directory or contents: {target.parent}")
    info = os.stat(_NAME, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Expected a regular skill file without links: {target}")
    fd = os.open(_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            raise ValueError(f"Skill changed during verification: {target}")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "source": _SOURCE,
        "path": str(target),
        "directory": _identity(folder),
        "file": _identity(info),
        "ctime_ns": info.st_ctime_ns,
        "sha256": digest,
    }


def _sync(target: Path, previous: dict | None, install: bool) -> tuple[str, dict]:
    data = _bundled_skill()
    digest = hashlib.sha256(data).hexdigest()
    with contextlib.ExitStack() as stack:
        # Pin each directory while working inside it. Never follow agent-folder links.
        parent = os.open(Path.home(), os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, parent)
        for name in (".agents", "skills"):
            if install:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=parent)
            parent = os.open(name, _DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)

        created = False
        if install:
            try:
                os.mkdir("spotter", mode=0o700, dir_fd=parent)
                created = True
            except FileExistsError:
                if previous is None:
                    raise ValueError(
                        f"Skill directory already occupied: {target.parent}"
                    )
        directory = os.open("spotter", _DIRECTORY, dir_fd=parent)
        stack.callback(os.close, directory)
        if not created:
            if _snapshot(directory, target) != previous:
                raise ValueError(
                    f"Skill modified or replaced, leaving it untouched: {target}"
                )
            if previous["sha256"] == digest:
                return "unchanged", previous

        name = _NAME if created else f".skill-{secrets.token_hex(8)}"
        fd = os.open(name, _CREATE, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                written = _identity(os.fstat(fd))
                stream.write(data)
            if not created:
                if _snapshot(directory, target, name) != previous:
                    raise ValueError(f"Skill changed during update: {target}")
                os.replace(name, _NAME, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            if not created:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=directory)
        current = _snapshot(directory, target)
        if current["file"] != written or current["sha256"] != digest:
            raise ValueError(f"Skill changed during installation: {target}")
        return "installed" if created else "updated", current


def manage(
    home: Path, action: str, *, prompt: bool = False, auto_update: str | None = None
) -> str | None:
    """Return a status for explicit commands. Only open may ask for consent."""
    path = home / "skill.json"
    automatic = action == "open"
    interactive = prompt and sys.stdin.isatty() and sys.stderr.isatty()
    if automatic and not interactive and not path.exists():
        return None
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (home / "skill.lock").open("a") as lock:
        # A background open must never wait for a user answering another prompt.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if automatic else 0))
        except BlockingIOError:
            return None
        state = _load_state(path)
        if action == "auto-update":
            if auto_update not in ("on", "off"):
                raise ValueError("Expected 'on' or 'off' for auto-update.")
            enabled = auto_update == "on"
            if enabled and not state.get("installation"):
                raise ValueError(
                    "No managed skill installed. Run 'spotter skill install'."
                )
            if state.get("enabled") != enabled:
                _save_state(path, {**state, "enabled": enabled})
            return f"auto-update {auto_update}"
        if automatic:
            if not state:
                if not interactive:
                    return None
                print(
                    "Установить навык spotter в ~/.agents/skills/spotter/ и автоматически "
                    "обновлять его при открытии отчётов? [y/N] ",
                    file=sys.stderr,
                    end="",
                    flush=True,
                )
                answer = sys.stdin.readline()
                if not answer:
                    return None
                if answer.strip().lower() not in {"y", "yes", "д", "да"}:
                    _save_state(path, {"enabled": False})
                    return None
                # Remember the decision even if an occupied directory blocks setup.
                # Only a completed install can authorize future automatic writes.
                _save_state(path, {"enabled": True})
                action = "install"
            elif not state["enabled"]:
                return None

        previous = state.get("installation")
        if automatic and action == "open" and not previous:
            return None
        if action != "install" and not previous:
            raise ValueError("No managed skill installed. Run 'spotter skill install'.")
        target = Path.home() / ".agents" / "skills" / "spotter" / _NAME
        status, current = _sync(target, previous, action == "install")
        updated = {
            "enabled": action == "install" or state["enabled"],
            "installation": current,
        }
        if updated != state:
            _save_state(path, updated)
        return status
