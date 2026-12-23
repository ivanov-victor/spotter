"""Shared skill lifecycle. All file operations use an isolated home."""

import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from spotter import cli, skill


@pytest.fixture()
def profile(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SPOTTER_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    Path("report.html").write_text("review", encoding="utf-8")
    return tmp_path / ".agents/skills/spotter/SKILL.md"


def setup_open(monkeypatch, answer="y\n", *, tty=True):
    stream = io.StringIO(answer)
    monkeypatch.setattr(sys, "stdin", stream)
    monkeypatch.setattr(stream, "isatty", lambda: tty)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty)
    monkeypatch.setattr(cli, "_ensure_daemon", dict)
    monkeypatch.setattr(cli, "_open_session", lambda *_: {"url": "http://localhost/"})
    monkeypatch.setattr(cli.webbrowser, "open", lambda *_: True)
    return stream


def test_install_from_another_directory(profile, capsys):
    assert cli.main(["skill", "update"]) == 1
    assert not profile.parent.exists()
    assert cli.main(["skill", "install"]) == 0
    content = profile.read_bytes()
    assert content == skill._bundled_skill()
    assert content.startswith(b"---\nname: spotter\ndescription: >-\n  Use `spotter`")
    assert b"\n---\n# Spotter" in content and b"## Workflow" in content
    record = json.loads(Path("state/skill.json").read_text())["installation"]
    assert record["sha256"] == hashlib.sha256(content).hexdigest()
    assert record["path"] == str(profile)
    assert not Path("state/daemon.json").exists()
    before = profile.stat()
    assert cli.main(["skill", "install"]) == cli.main(["skill", "update"]) == 0
    assert profile.stat().st_mtime_ns == before.st_mtime_ns
    assert capsys.readouterr().out.count("status: unchanged") == 2


@pytest.mark.parametrize("answer", ["n\n", "\n", "yes\n"])
def test_first_open_remembers_answer(profile, monkeypatch, capsys, answer):
    stream = setup_open(monkeypatch, answer * 2)
    assert cli.main(["open", "report.html", "--no-browser"]) == 0
    assert stream.tell() == 0
    for _ in range(2):
        assert cli.main(["open", "report.html"]) == 0
    assert stream.readline() == answer
    assert profile.exists() == (answer == "yes\n")
    output = capsys.readouterr()
    assert output.err.count("[y/N]") == 1
    assert output.out.count("status: opened") == 3


def test_background_open_defers_question(profile, monkeypatch):
    stream = setup_open(monkeypatch, tty=False)
    assert cli.main(["open", "report.html"]) == 0
    assert not profile.exists() and stream.tell() == 0
    setup_open(monkeypatch)
    assert cli.main(["open", "report.html"]) == 0
    assert profile.exists()


def test_auto_update_rollback_and_manual_override(profile, monkeypatch):
    setup_open(monkeypatch, tty=False)
    assert cli.main(["skill", "install"]) == 0
    original = profile.read_bytes()
    for version in (b"v2", b"v3", original):
        monkeypatch.setattr(skill, "_bundled_skill", lambda v=version: v)
        assert cli.main(["open", "report.html", "--no-browser"]) == 0
        assert profile.read_bytes() == version
    assert cli.main(["skill", "auto-update", "off"]) == 0
    monkeypatch.setattr(skill, "_bundled_skill", lambda: b"manual")
    assert cli.main(["open", "report.html"]) == 0
    assert profile.read_bytes() == original
    assert cli.main(["skill", "update"]) == 0
    monkeypatch.setattr(skill, "_bundled_skill", lambda: b"latest")
    assert cli.main(["open", "report.html"]) == 0
    assert profile.read_bytes() == b"manual"
    assert cli.main(["skill", "install"]) == 0
    assert profile.read_bytes() == b"latest"
    assert json.loads(Path("state/skill.json").read_text())["enabled"]


def test_toggle_only_changes_preference(profile, monkeypatch, capsys):
    setup_open(monkeypatch, tty=False)
    assert cli.main(["skill", "auto-update", "on"]) == 1
    assert "spotter skill install" in capsys.readouterr().err
    assert not profile.exists()
    assert cli.main(["skill", "install"]) == 0
    original = profile.read_bytes()
    monkeypatch.setattr(skill, "_bundled_skill", lambda: b"new")
    for setting in ("off", "off", "on", "on"):
        assert cli.main(["skill", "auto-update", setting]) == 0
        assert profile.read_bytes() == original
        assert json.loads(Path("state/skill.json").read_text())["enabled"] == (
            setting == "on"
        )
    assert cli.main(["open", "report.html"]) == 0
    assert profile.read_bytes() == b"new"


@pytest.mark.parametrize("other", ["empty", "identical", "foreign", "symlink"])
def test_never_adopt_existing_directory(profile, monkeypatch, capsys, other):
    setup_open(monkeypatch)
    profile.parent.mkdir(parents=True)
    if other == "symlink":
        profile.parent.rename("other")
        profile.parent.symlink_to(Path.cwd() / "other")
    if other != "empty":
        profile.write_bytes(
            skill._bundled_skill() if other == "identical" else b"other"
        )
    before = profile.read_bytes() if profile.exists() else None
    assert cli.main(["open", "report.html"]) == 0
    assert cli.main(["skill", "install"]) == 1
    monkeypatch.setattr(skill, "_bundled_skill", lambda: b"v2")
    assert cli.main(["open", "report.html"]) == 0
    assert cli.main(["skill", "update"]) == 1
    assert capsys.readouterr().err.count("[y/N]") == 1
    assert (profile.read_bytes() if profile.exists() else None) == before


@pytest.mark.parametrize(
    "change",
    [
        "edit",
        "replace",
        "folder",
        "link",
        "hardlink",
        "extra",
        "missing",
        "lost",
        "invalid",
    ],
)
def test_conflict_preserves_file(profile, monkeypatch, change):
    setup_open(monkeypatch, tty=False)
    assert cli.main(["skill", "install"]) == 0
    state = Path("state/skill.json")
    original = profile.read_bytes()
    if change == "edit":
        profile.write_bytes(b"local")
    elif change == "replace":
        profile.rename("old")
        profile.write_bytes(original)
    elif change == "folder":
        profile.parent.rename("old")
        profile.parent.mkdir()
        (Path("old") / profile.name).rename(profile)
    elif change == "link":
        profile.rename("old")
        profile.symlink_to(Path.cwd() / "old")
    elif change == "hardlink":
        os.link(profile, "other")
    elif change == "extra":
        profile.with_name("other").touch()
    elif change == "missing":
        profile.unlink()
    elif change == "lost":
        state.unlink()
    else:
        state.write_text("{")
    monkeypatch.setattr(skill, "_bundled_skill", lambda: b"v2")
    assert cli.main(["open", "report.html"]) == 0
    assert cli.main(["skill", "update"]) == 1
    assert cli.main(["skill", "install"]) == 1
    if change == "missing":
        assert not profile.exists()
    else:
        assert profile.read_bytes() == (b"local" if change == "edit" else original)


def test_failed_replace_does_not_block_review(profile, monkeypatch, capsys):
    setup_open(monkeypatch, tty=False)
    assert cli.main(["skill", "install"]) == 0
    original = profile.read_bytes()
    monkeypatch.setattr(skill, "_bundled_skill", lambda: b"update")

    def fail(*args, **kwargs):
        raise PermissionError("write denied")

    monkeypatch.setattr(os, "replace", fail)
    assert cli.main(["open", "report.html"]) == 0
    assert "write denied" in capsys.readouterr().err
    assert profile.read_bytes() == original
    assert list(profile.parent.iterdir()) == [profile]


def test_parallel_install(profile):
    args = [sys.executable, "-m", "spotter.cli", "skill", "install"]
    with subprocess.Popen(args) as first, subprocess.Popen(args) as second:
        assert first.wait(timeout=10) == second.wait(timeout=10) == 0
    assert profile.read_bytes() == skill._bundled_skill()
    assert cli.main(["skill", "update"]) == 0
