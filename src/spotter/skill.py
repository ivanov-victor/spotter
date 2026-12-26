"""Install and maintain the shared agent skill without starting the daemon."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
from importlib.resources import files
from pathlib import Path

from spotter import ensure_private_home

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


def _open_directory(parent: int, path: Path) -> int:
    try:
        return os.open(path.name, _DIRECTORY, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if stat.S_ISLNK(
            os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode
        ):
            raise ValueError(f"Cannot write through a symbolic link: {path}") from exc
        raise


def _snapshot(
    directory: int, target: Path, temporary: str | None = None
) -> dict | None:
    # Check both the pinned directory and the name agents will actually read.
    folder = os.fstat(directory)
    entries = set(os.listdir(directory))
    if ".DS_Store" in entries:
        finder = os.stat(".DS_Store", dir_fd=directory, follow_symlinks=False)
        if stat.S_ISREG(finder.st_mode) and finder.st_nlink == 1:
            entries.remove(".DS_Store")
    if temporary is not None:
        entries.discard(temporary)
    if not os.path.samestat(folder, target.parent.lstat()) or entries - {_NAME}:
        raise ValueError(f"Unexpected skill directory or contents: {target.parent}")
    if not entries:
        return None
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
        "sha256": digest,
    }


def _discard_temporary(directory: int, name: str, prepared: dict) -> None:
    # A crash can leave the staging name alongside either the old or new file.
    if not re.fullmatch(r"\.skill-[0-9a-f]{16}", name):
        raise ValueError("Invalid temporary skill name")
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or _identity(info) != prepared["file"]:
        raise ValueError(f"Temporary skill was replaced: {name}")
    os.unlink(name, dir_fd=directory)


def _publish(
    directory: int,
    target: Path,
    path: Path,
    state: dict,
    previous: dict | None,
    data: bytes,
) -> dict:
    name = f".skill-{secrets.token_hex(8)}"
    prepared = {
        "source": _SOURCE,
        "path": str(target),
        "directory": _identity(os.fstat(directory)),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    fd = None
    try:
        fd = os.open(name, _CREATE, 0o600, dir_fd=directory)
        prepared["file"] = _identity(os.fstat(fd))
        with os.fdopen(fd, "wb", closefd=False) as stream:
            # Record both possible outcomes before publishing anything.
            pending = {"prepared": prepared, "temporary": name}
            _save_state(path, {**state, "pending": pending})
            stream.write(data)
        if _snapshot(directory, target, name) != previous:
            raise ValueError(f"Skill changed during update: {target}")
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if _identity(info) != prepared["file"] or info.st_nlink != 1:
            raise ValueError(f"Temporary skill changed during update: {target}")
        if previous is None:
            # Publish the whole file without replacing a concurrently created name.
            os.link(
                name,
                _NAME,
                src_dir_fd=directory,
                dst_dir_fd=directory,
                follow_symlinks=False,
            )
        else:
            os.replace(name, _NAME, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        if fd is not None:
            try:
                # Retry a failed identity check only while we still hold the file.
                if "file" not in prepared:
                    with contextlib.suppress(OSError):
                        prepared["file"] = _identity(os.fstat(fd))
                if "file" in prepared:
                    _discard_temporary(directory, name, prepared)
            finally:
                os.close(fd)
    if _snapshot(directory, target) != prepared:
        raise ValueError(f"Skill changed during installation: {target}")
    return prepared


def _sync(path: Path, state: dict, action: str) -> tuple[str, dict] | None:
    target = Path.home() / ".agents" / "skills" / "spotter" / _NAME
    install = action == "install"
    previous = state.get("installation")
    pending = state.get("pending", {})
    prepared = pending.get("prepared")
    data = _bundled_skill()
    with contextlib.ExitStack() as stack:
        parent = os.open(Path.home(), os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, parent)
        folder = Path.home()
        for name in (".agents", "skills"):
            folder = folder / name
            if install:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=parent)
            parent = _open_directory(parent, folder)
            stack.callback(os.close, parent)

        try:
            directory = _open_directory(parent, target.parent)
        except FileNotFoundError:
            # Rollback may have removed the directory but failed to restore skill.json.
            if action == "open" and previous is None and prepared:
                return None
            if not install:
                raise ValueError(
                    f"Missing {target.parent}. Run 'spotter skill install'."
                )
            # Intent alone never authorizes adopting an existing directory.
            intent = {"enabled": True, "pending": {"path": str(target)}}
            _save_state(path, intent)
            os.mkdir(target.parent.name, mode=0o700, dir_fd=parent)
            directory = _open_directory(parent, target.parent)
            stack.callback(os.close, directory)
            try:
                return "installed", _publish(
                    directory, target, path, intent, None, data
                )
            except BaseException:
                # Roll back only our own empty directory, never a published file.
                with contextlib.suppress(OSError):
                    if os.path.samestat(os.fstat(directory), target.parent.lstat()):
                        os.rmdir(target.parent.name, dir_fd=parent)
                        # Restore settings only after removing our empty directory.
                        if state:
                            _save_state(path, state)
                        else:
                            path.unlink(missing_ok=True)
                raise

        stack.callback(os.close, directory)
        if prepared:
            if (
                prepared["source"] != _SOURCE
                or prepared["path"] != str(target)
                or prepared["directory"] != _identity(os.fstat(directory))
            ):
                raise ValueError(f"Check the interrupted skill installation: {target}")
            _discard_temporary(directory, pending["temporary"], prepared)
        elif not previous:
            raise ValueError(
                f"Skill directory already occupied. Check its contents: {target.parent}"
            )

        current = _snapshot(directory, target)
        if current and current == prepared:
            # Replacement succeeded, but the final state write did not.
            previous = current
        elif current != previous:
            raise ValueError(
                f"Skill modified or replaced. Check before reinstalling: {target}"
            )
        if previous is None and not install:
            raise ValueError(
                f"Incomplete installation at {target}. Run 'spotter skill install'."
            )
        if previous and previous["sha256"] == hashlib.sha256(data).hexdigest():
            return "unchanged", previous
        if previous:
            state = {"enabled": install or state["enabled"], "installation": previous}
        status = "updated" if previous else "installed"
        return status, _publish(directory, target, path, state, previous, data)


def manage(home: Path, action: str, *, auto_update: str | None = None) -> str | None:
    """Only explicit installation can create a skill. Opening a report never prompts."""
    path = home / "skill.json"
    automatic = action == "open"
    if automatic and not path.exists():
        return None
    ensure_private_home(home)
    with (home / "skill.lock").open("a") as lock:
        # Opening a report must never wait for another skill operation.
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

        if automatic and not state.get("enabled"):
            return None
        if not state.get("installation") and not state.get("pending", {}).get(
            "prepared"
        ):
            if automatic:
                return None
            if action != "install":
                raise ValueError(
                    "No managed skill installed. Run 'spotter skill install'."
                )
        if state.get("installation"):
            # Older versions recorded ctime, which changes on chmod and xattr edits.
            state["installation"].pop("ctime_ns", None)
        result = _sync(path, state, action)
        if result is None:
            return None
        status, current = result
        updated = {
            "enabled": action == "install" or state["enabled"],
            "installation": current,
        }
        if updated != state:
            _save_state(path, updated)
        return status
