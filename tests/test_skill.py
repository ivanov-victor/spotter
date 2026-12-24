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
def profile(isolated_home):
    Path("report.html").write_text("review", encoding="utf-8")
    return isolated_home / ".agents/skills/spotter/SKILL.md"


def setup_open(monkeypatch, *, tty=True):
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stream)
    monkeypatch.setattr(stream, "readline", lambda: pytest.fail("open read stdin"))
    monkeypatch.setattr(stream, "isatty", lambda: tty)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty)
    monkeypatch.setattr(cli, "_ensure_daemon", dict)
    monkeypatch.setattr(cli, "_open_session", lambda *_: {"url": "http://localhost/"})
    opened = []
    monkeypatch.setattr(cli.webbrowser, "open", opened.append)
    return opened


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


@pytest.mark.parametrize("tty", [True, False])
def test_open_never_prompts_or_installs(profile, monkeypatch, capsys, tty):
    opened = setup_open(monkeypatch, tty=tty)
    assert cli.main(["open", "report.html", "--no-browser"]) == 0
    assert cli.main(["open", "report.html"]) == 0
    assert opened == ["http://localhost/"]
    assert not profile.parent.exists()
    assert not Path("state").exists()
    output = capsys.readouterr()
    assert not output.err
    assert output.out.count("status: opened") == 2


def test_install_hint_is_offline(profile, capsys):
    with pytest.raises(SystemExit) as result:
        cli.main(["--help"])
    assert result.value.code == 0
    assert "spotter skill install" in capsys.readouterr().out
    assert not profile.exists() and not Path("state").exists()


@pytest.mark.parametrize("enabled", [False, True])
def test_legacy_answer_does_not_install(profile, monkeypatch, enabled):
    setup_open(monkeypatch)
    Path("state").mkdir()
    Path("state/skill.json").write_text(json.dumps({"enabled": enabled}))
    assert cli.main(["open", "report.html"]) == 0
    assert not profile.parent.exists()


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
    assert "[y/N]" not in capsys.readouterr().err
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

    replace = os.replace

    def fail(src, dst, **kwargs):
        if dst == profile.name:
            raise PermissionError("write denied")
        replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", fail)
    assert cli.main(["open", "report.html"]) == 0
    assert "write denied" in capsys.readouterr().err
    assert profile.read_bytes() == original
    assert list(profile.parent.iterdir()) == [profile]
    monkeypatch.setattr(os, "replace", replace)
    assert cli.main(["open", "report.html"]) == 0
    assert profile.read_bytes() == b"update"
    assert "pending" not in json.loads(Path("state/skill.json").read_text())


@pytest.mark.parametrize("conflict", [False, True])
def test_first_publish_is_complete_and_exclusive(profile, monkeypatch, conflict):
    def interrupt(src, dst, **kwargs):
        assert not profile.exists()
        assert profile.with_name(src).read_bytes() == skill._bundled_skill()
        if conflict:
            profile.write_bytes(b"other")
            return link(src, dst, **kwargs)
        raise KeyboardInterrupt

    link = os.link
    with monkeypatch.context() as patch:
        patch.setattr(os, "link", interrupt)
        if conflict:
            assert cli.main(["skill", "install"]) == 1
        else:
            with pytest.raises(KeyboardInterrupt):
                cli.main(["skill", "install"])
    if conflict:
        assert cli.main(["skill", "install"]) == 1
        assert profile.read_bytes() == b"other"
    else:
        assert not profile.exists()
        assert cli.main(["skill", "install"]) == 0
        assert profile.read_bytes() == skill._bundled_skill()


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("change", ["none", "edit", "replace"])
def test_recover_after_failed_state_commit(profile, monkeypatch, first, change):
    setup_open(monkeypatch)
    if not first:
        assert cli.main(["skill", "install"]) == 0
    monkeypatch.setattr(skill, "_bundled_skill", lambda: b"new")
    save = skill._save_state

    def fail_commit(path, state):
        if "pending" not in state:
            raise OSError("disk full")
        save(path, state)

    with monkeypatch.context() as patch:
        patch.setattr(skill, "_save_state", fail_commit)
        assert cli.main(["skill", "install" if first else "update"]) == 1
    state = Path("state/skill.json")
    assert "pending" in json.loads(state.read_text())
    assert profile.read_bytes() == b"new"
    if change == "edit":
        profile.write_bytes(b"manual")
    elif change == "replace":
        profile.rename("moved")
        profile.write_bytes(b"new")
    before = profile.stat()
    assert cli.main(["open", "report.html"]) == 0
    assert os.path.samestat(profile.stat(), before)
    if change == "none":
        assert "pending" not in json.loads(state.read_text())
        assert cli.main(["skill", "update"]) == 0
    else:
        assert cli.main(["skill", "install"]) == 1
        assert profile.read_bytes() == (b"manual" if change == "edit" else b"new")


def test_recover_after_first_link_before_cleanup(profile, monkeypatch):
    # Simulate a process exit with both names still pointing to the same file.
    with monkeypatch.context() as patch:
        patch.setattr(skill, "_discard_temporary", lambda *_: None)
        assert cli.main(["skill", "install"]) == 1
    before = profile.stat()
    assert before.st_nlink == 2
    assert cli.main(["skill", "install"]) == 0
    assert os.path.samestat(before, profile.stat())
    assert list(profile.parent.iterdir()) == [profile]
    assert "pending" not in json.loads(Path("state/skill.json").read_text())


def test_interrupted_first_stage_retries(profile, monkeypatch):
    save = skill._save_state

    def fail_prepare(path, state):
        if state.get("pending", {}).get("prepared"):
            raise OSError("disk full")
        save(path, state)

    with monkeypatch.context() as patch:
        patch.setattr(skill, "_save_state", fail_prepare)
        assert cli.main(["skill", "install"]) == 1
    assert not profile.parent.exists()
    assert cli.main(["skill", "install"]) == 0
    assert profile.read_bytes() == skill._bundled_skill()


def test_intent_cannot_adopt_unverified_directory(profile, monkeypatch):
    mkdir = os.mkdir

    def interrupt(name, *args, **kwargs):
        mkdir(name, *args, **kwargs)
        if name == "spotter":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", interrupt)
        with pytest.raises(KeyboardInterrupt):
            cli.main(["skill", "install"])
    assert profile.parent.is_dir()
    assert cli.main(["skill", "install"]) == 1
    assert not profile.exists()


def test_finder_and_legacy_metadata(profile, monkeypatch):
    assert cli.main(["skill", "install"]) == 0
    state = Path("state/skill.json")
    record = json.loads(state.read_text())
    record["installation"]["ctime_ns"] = 1
    state.write_text(json.dumps(record))
    profile.chmod(0o640)
    finder = profile.with_name(".DS_Store")
    finder.write_bytes(b"finder")
    monkeypatch.setattr(skill, "_bundled_skill", lambda: b"new")
    assert cli.main(["skill", "update"]) == 0
    assert profile.read_bytes() == b"new"
    assert finder.read_bytes() == b"finder"
    finder.unlink()
    finder.symlink_to(profile)
    assert cli.main(["skill", "update"]) == 1


@pytest.mark.parametrize(
    "parent", [".agents", ".agents/skills", ".agents/skills/spotter"]
)
def test_directory_symlink_reports_path(profile, capsys, parent):
    folder = Path.home() / parent
    folder.parent.mkdir(parents=True, exist_ok=True)
    redirected = Path.home() / "elsewhere"
    redirected.mkdir()
    folder.symlink_to(redirected)
    assert cli.main(["skill", "install"]) == 1
    message = capsys.readouterr().err
    assert str(folder) in message and "symbolic link" in message
    assert not list(redirected.iterdir())


def test_parallel_install(profile):
    args = [sys.executable, "-m", "spotter.cli", "skill", "install"]
    with subprocess.Popen(args) as first, subprocess.Popen(args) as second:
        assert first.wait(timeout=10) == second.wait(timeout=10) == 0
    assert profile.read_bytes() == skill._bundled_skill()
    assert cli.main(["skill", "update"]) == 0
