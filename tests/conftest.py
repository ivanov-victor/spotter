"""Keep each test and its Spotter subprocesses in a disposable profile."""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SPOTTER_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    return home
