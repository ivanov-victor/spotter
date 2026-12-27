"""Tests for the report catalog, default ~/.spotter/reports/ paths, and `spotter reports` (stage 1.3)."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from spotter import cli
from spotter.daemon import _extract_html_title, _read_html_title, create_app
from spotter.history import History


@contextmanager
def server():
    with TestClient(
        create_app("test-token", 8077),
        base_url="http://127.0.0.1:8077",
        headers={"X-Spotter-Token": "test-token"},
    ) as client:
        yield client


def test_extract_html_title_priority_and_fallback() -> None:
    assert _extract_html_title(
        "<html><head><title>  План &amp; Схема  </title></head><body><h1>Другой</h1></body></html>",
        "fallback",
    ) == "План & Схема"
    assert _extract_html_title(
        "<html><body><h1>  Заголовок\n  страницы  </h1></body></html>",
        "fallback",
    ) == "Заголовок страницы"
    assert _extract_html_title("<html><body><p>No title</p></body></html>", "plan") == "plan"
    long_title = "A" * 200
    assert len(_extract_html_title(f"<title>{long_title}</title>", "plan")) == 140


def test_default_report_path_distinguishes_same_name_projects(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "spotter_home"
    monkeypatch.setenv("SPOTTER_HOME", str(home))
    repo_a = tmp_path / "a" / "app"
    repo_b = tmp_path / "b" / "app"
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)

    path_a = cli._default_report_path("plan.html", project_root=repo_a, home=home)
    path_b = cli._default_report_path("plan", project_root=repo_b, home=home)
    assert path_a != path_b
    assert path_a.is_relative_to(home / "reports")
    assert path_b.is_relative_to(home / "reports")
    assert path_a.name == "plan.html"
    assert path_b.name == "plan.html"

    # Non-ASCII and traversal characters produce safe, collision-free names inside reports/.
    weird = cli._default_report_path("../../План запуска", project_root=repo_a, home=home)
    assert weird.is_relative_to(home / "reports")
    assert ".." not in weird.parts
    assert weird.suffix == ".html"

    mixed_a = cli._default_report_path("plan запуск", project_root=repo_a, home=home)
    mixed_b = cli._default_report_path("plan релиз", project_root=repo_a, home=home)
    assert mixed_a != mixed_b
    assert mixed_a.is_relative_to(home / "reports")
    assert mixed_b.is_relative_to(home / "reports")

    # Long ASCII names sharing the first 40 characters do not collide.
    long_a = cli._default_report_path(
        "migration-plan-for-billing-service-part-1", project_root=repo_a, home=home
    )
    long_b = cli._default_report_path(
        "migration-plan-for-billing-service-part-2", project_root=repo_a, home=home
    )
    assert long_a != long_b
    assert long_a.is_relative_to(home / "reports")
    assert long_b.is_relative_to(home / "reports")


def test_open_registers_reports_and_filters_by_project_and_title(tmp_path: Path) -> None:
    proj_a = tmp_path / "spotter"
    proj_b = tmp_path / "website"
    proj_a.mkdir()
    proj_b.mkdir()
    file_a = proj_a / "plan.html"
    file_b = proj_b / "plan.html"
    file_a.write_text("<html><head><title>План внедрения</title></head></html>", encoding="utf-8")
    file_b.write_text("<html><body><h1>План запуска сайта</h1></body></html>", encoding="utf-8")

    with server() as client:
        first = client.post(
            "/api/sessions/open",
            json={
                "path": str(file_a),
                "project": str(proj_a),
                "tool": "codex",
                "conversation_id": "codex-1",
            },
        ).raise_for_status().json()
        client.post(
            "/api/sessions/open",
            json={
                "path": str(file_b),
                "project": str(proj_b),
                "tool": "agy",
                "conversation_id": "agy-2",
            },
        ).raise_for_status()

        # Clearing chat history must NOT erase report catalog or dialog links.
        client.post(
            f"/api/sessions/{first['session_id']}/feedback",
            json={"general_message": "note"},
        ).raise_for_status()
        client.post("/api/history", json={"path": str(file_a), "clear": True}).raise_for_status()

        # Filter by project.
        in_a = client.get("/api/reports", params={"project": str(proj_a)}).raise_for_status().json()["reports"]
        assert len(in_a) == 1
        assert in_a[0]["title"] == "План внедрения"
        assert in_a[0]["tool"] == "codex"
        assert in_a[0]["exists"] is True

        # Case-insensitive Cyrillic search across all projects.
        matched = client.get("/api/reports", params={"q": "ЗАПУСКА"}).raise_for_status().json()["reports"]
        assert len(matched) == 1
        assert matched[0]["title"] == "План запуска сайта"
        assert matched[0]["tool"] == "agy"

        # All reports ordered newest first.
        all_reports = client.get("/api/reports").raise_for_status().json()["reports"]
        assert [r["title"] for r in all_reports] == ["План запуска сайта", "План внедрения"]

        # Reopening with same path preserves initial project and updates title when changed.
        file_a.write_text("<title>План внедрения v2</title>", encoding="utf-8")
        client.post(
            "/api/sessions/open",
            json={"path": str(file_a), "project": str(tmp_path / "other")},
        ).raise_for_status()
        refreshed = client.get("/api/reports", params={"project": str(proj_a)}).raise_for_status().json()["reports"]
        assert len(refreshed) == 1
        assert refreshed[0]["title"] == "План внедрения v2"
        assert refreshed[0]["project"] == str(proj_a)


def test_cli_reports_non_interactive_json_and_path(tmp_path: Path, monkeypatch, capsys) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    for repo in (repo_a, repo_b):
        repo.mkdir()
        (repo / ".git").mkdir()

    monkeypatch.chdir(repo_a)
    assert cli.main(["path", "arch-plan", "--mkdir"]) == 0
    created_path = Path(capsys.readouterr().out.strip())
    assert created_path.parent.is_dir()
    assert created_path.is_relative_to(Path(os.environ["SPOTTER_HOME"]) / "reports")
    created_path.write_text("<title>Архитектура</title>", encoding="utf-8")

    other_file = repo_b / "plan.html"
    other_file.write_text("<title>План запуска</title>", encoding="utf-8")

    # Seed SQLite directly to verify `spotter reports` works completely offline (no daemon).
    from spotter.models import SessionState

    history = History(Path(os.environ["SPOTTER_HOME"]))
    history.register_report(
        SessionState(session_id=cli._compute_session_id(created_path), file_path=created_path),
        title="Архитектура",
        project=str(repo_a.resolve()),
        now=100.0,
    )
    history.register_report(
        SessionState(session_id=cli._compute_session_id(other_file), file_path=other_file),
        title="План запуска",
        project=str(repo_b.resolve()),
        now=200.0,
    )

    assert cli.main(["reports", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [r["title"] for r in data["reports"]] == ["Архитектура"]

    assert cli.main(["reports", "--all", "--json"]) == 0
    data_all = json.loads(capsys.readouterr().out)
    assert [r["title"] for r in data_all["reports"]] == ["План запуска", "Архитектура"]

    assert cli.main(["reports", "--all", "-q", "запуска", "--no-interactive"]) == 0
    text_out = capsys.readouterr().out
    assert "План запуска" in text_out
    assert "Архитектура" not in text_out


def test_reports_picker_state_navigation_search_toggle_and_select() -> None:
    reports = [
        {"title": "План A", "project": "/p/spotter", "path": "/p/spotter/a.html", "tool": "codex", "exists": True, "last_opened_at": 300.0},
        {"title": "Отчёт B", "project": "/p/spotter", "path": "/p/spotter/b.html", "tool": "agy", "exists": True, "last_opened_at": 200.0},
        {"title": "План запуска", "project": "/p/site", "path": "/p/site/c.html", "tool": None, "exists": True, "last_opened_at": 100.0},
    ]
    state = cli._ReportsPickerState(reports, current_project="/p/spotter")
    assert [r["title"] for r in state.visible_reports()] == ["План A", "Отчёт B"]

    state.handle_key("DOWN")
    assert state.selected_index == 1
    state.handle_key("a")
    assert state.show_all is True
    assert state.selected_index == 0
    assert len(state.visible_reports()) == 3

    # Search in Cyrillic.
    state.handle_key("/")
    for ch in "зап":
        state.handle_key(ch)
    assert [r["title"] for r in state.visible_reports()] == ["План запуска"]

    action, chosen = state.handle_key("ENTER")
    assert action == "open"
    assert chosen["title"] == "План запуска"

    # ESC exits search mode and clears query.
    action, _ = state.handle_key("ESC")
    assert action == "continue"
    assert state.search_mode is False
    assert state.query == ""
    assert len(state.visible_reports()) == 3

    action, _ = state.handle_key("q")
    assert action == "quit"


def test_format_report_row_sanitizes_ansi_and_control_chars() -> None:
    report = {
        "title": "План \x1b[2J\x1b]52;c;ZXZpbA==\x07запуска\r\nподмена",
        "project": "/tmp/my\x1b[31mproj",
        "path": "/tmp/my\rproj/plan.html",
        "tool": "codex",
        "exists": True,
        "last_opened_at": 100.0,
    }
    row = cli._format_report_row(report)
    assert "\x1b" not in row
    assert "\x07" not in row
    assert "\r" not in row
    assert "План запуска подмена" in row
    assert "myproj" in row


def test_reports_picker_viewport_scrolling_and_limit() -> None:
    reports = [
        {
            "title": f"Report {i}",
            "project": "/p/spotter",
            "path": f"/p/spotter/r{i}.html",
            "tool": "codex",
            "exists": True,
            "last_opened_at": float(1000 - i),
        }
        for i in range(25)
    ]
    state = cli._ReportsPickerState(reports, current_project="/p/spotter", limit=20)
    assert len(state.visible_reports()) == 20

    # With max_lines=10 -> page_size=(10-4)//2 = 3 items shown at once.
    top_screen = cli._render_reports_screen(state, max_lines=10)
    assert "Report 0" in top_screen
    assert "Report 19" not in top_screen
    assert "Showing 1-3 of 20" in top_screen

    for _ in range(15):
        state.handle_key("DOWN")
    mid_screen = cli._render_reports_screen(state, max_lines=10)
    assert "> Report 15" in mid_screen
    assert "Showing 15-17 of 20" in mid_screen


def test_read_html_title_reads_prefix_only(tmp_path: Path) -> None:
    large = tmp_path / "large.html"
    # Title in leading prefix, followed by >100 KB of filler.
    large.write_text(
        "<title>Большой отчёт</title>" + ("x" * 120_000),
        encoding="utf-8",
    )
    assert _read_html_title(large) == "Большой отчёт"

    # Title past the 64 KB prefix falls back to filename stem.
    late = tmp_path / "late_title.html"
    late.write_text((" " * 70_000) + "<title>Too Late</title>", encoding="utf-8")
    assert _read_html_title(late) == "late_title"


def test_list_reports_limit_none_returns_all(tmp_path: Path) -> None:
    from spotter.models import SessionState

    history = History(tmp_path / "state")
    for i in range(5):
        p = tmp_path / f"r{i}.html"
        p.write_text(f"<title>R{i}</title>", encoding="utf-8")
        session = SessionState(session_id=cli._compute_session_id(p), file_path=p)
        history.register_report(
            session,
            title=f"R{i}",
            project="/p/spotter",
            now=float(i),
        )
        history.link_dialog(
            session,
            project="/p/spotter",
            tool="codex",
            conversation_id=f"conv-{i}",
            now=float(i),
        )
    assert len(history.list_reports(limit=None)) == 5
    assert len(history.list_reports(limit=2)) == 2
    assert history.list_reports(limit=0) == []
    newest = history.list_reports(limit=1)
    assert len(newest) == 1
    assert newest[0]["title"] == "R4"
    assert newest[0]["tool"] == "codex"
    assert newest[0]["dialogs"][0]["conversation_id"] == "conv-4"


def test_restore_open_does_not_touch_report_catalog(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_a.mkdir()
    file_a = proj_a / "a.html"
    file_b = proj_a / "b.html"
    file_a.write_text("<title>Report A</title>", encoding="utf-8")
    file_b.write_text("<title>Report B</title>", encoding="utf-8")

    with server() as client:
        client.post(
            "/api/sessions/open",
            json={"path": str(file_a), "project": str(proj_a)},
        ).raise_for_status()
        before = client.get("/api/reports", params={"project": str(proj_a)}).raise_for_status().json()["reports"]
        assert len(before) == 1
        original_ts = before[0]["last_opened_at"]

        # Restoring an existing report must not bump last_opened_at.
        client.post(
            "/api/sessions/open",
            json={"path": str(file_a), "restore": True},
        ).raise_for_status()
        after = client.get("/api/reports", params={"project": str(proj_a)}).raise_for_status().json()["reports"]
        assert len(after) == 1
        assert after[0]["last_opened_at"] == original_ts

        # Restoring an unregistered report must not add it to the catalog.
        client.post(
            "/api/sessions/open",
            json={"path": str(file_b), "restore": True},
        ).raise_for_status()
        all_reports = client.get("/api/reports").raise_for_status().json()["reports"]
        assert [r["path"] for r in all_reports] == [str(file_a.resolve())]


def test_reports_picker_open_preserves_selected_project(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "spotter_home"
    monkeypatch.setenv("SPOTTER_HOME", str(home))
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    for repo in (repo_a, repo_b):
        repo.mkdir()
        (repo / ".git").mkdir()

    report_b = cli._default_report_path("other-plan", project_root=repo_b, home=home)
    report_b.parent.mkdir(parents=True, exist_ok=True)
    report_b.write_text("<title>Other Plan</title>", encoding="utf-8")

    from spotter.models import SessionState

    History(home).register_report(
        SessionState(session_id=cli._compute_session_id(report_b), file_path=report_b),
        title="Other Plan",
        project=str(repo_b.resolve()),
        now=100.0,
    )

    captured: list[dict] = []

    def fake_http(method, url, *, token=None, payload=None, timeout=5.0):
        captured.append({"method": method, "url": url, "payload": payload})
        return 200, {"url": "http://127.0.0.1:8077/view/x", "has_active_viewers": True}

    monkeypatch.setenv("CODEX_THREAD_ID", "caller-codex-99")
    monkeypatch.chdir(repo_a)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        cli,
        "_run_reports_picker",
        lambda _state: ("open", {"path": str(report_b), "project": str(repo_b.resolve())}),
    )
    monkeypatch.setattr(
        cli, "_ensure_daemon", lambda: {"host": "127.0.0.1", "port": 8077, "token": "tok"}
    )
    monkeypatch.setattr(cli, "_http_json", fake_http)
    monkeypatch.setattr(cli.webbrowser, "open", lambda _url: True)

    assert cli.main(["reports", "--all"]) == 0
    assert len(captured) == 1
    assert captured[0]["payload"]["project"] == str(repo_b.resolve())
    assert "tool" not in captured[0]["payload"]
    assert "conversation_id" not in captured[0]["payload"]


def test_render_reports_screen_clips_long_lines_to_terminal_width() -> None:
    report = {
        "title": "Very Long Report Title " * 7,
        "project": "/p/" + ("project-" * 10),
        "path": "/p/" + ("nested/" * 22) + "report.html",
        "tool": "codex",
        "exists": True,
        "last_opened_at": 100.0,
    }
    state = cli._ReportsPickerState([report], current_project=report["project"], show_all=True)
    screen = cli._render_reports_screen(state, max_lines=10, max_cols=40)
    lines = screen.splitlines()
    assert len(lines) <= 10
    assert all(len(line) <= 39 for line in lines)
    assert any("…" in line for line in lines)


def test_picker_resume_single_multiple_and_missing_dialogs() -> None:
    single = {
        "title": "Single",
        "project": "/p/spotter",
        "path": "/p/spotter/single.html",
        "tool": "codex",
        "dialogs": [{"tool": "codex", "conversation_id": "codex-1", "is_creator": True, "last_opened_at": 100.0}],
        "exists": True,
        "last_opened_at": 300.0,
    }
    multiple = {
        "title": "Multiple",
        "project": "/p/spotter",
        "path": "/p/spotter/multi.html",
        "tool": "codex",
        "dialogs": [
            {"tool": "codex", "conversation_id": "codex-orig", "is_creator": True, "last_opened_at": 100.0},
            {"tool": "agy", "conversation_id": "agy-follow", "is_creator": False, "last_opened_at": 200.0},
        ],
        "exists": True,
        "last_opened_at": 200.0,
    }
    missing = {
        "title": "No Dialog",
        "project": "/p/spotter",
        "path": "/p/spotter/none.html",
        "tool": None,
        "dialogs": [],
        "exists": True,
        "last_opened_at": 100.0,
    }

    state = cli._ReportsPickerState([single, multiple, missing], current_project="/p/spotter")
    assert "Codex (+1)" in cli._format_report_row(multiple)

    # Search mode treats r/n as text, not shortcuts.
    state.handle_key("/")
    state.handle_key("r")
    state.handle_key("n")
    assert state.mode == "list"
    assert state.query == "rn"
    state.handle_key("ESC")
    assert state.query == ""

    # Single linked dialog resumes immediately.
    action, payload = state.handle_key("r")
    assert action == "resume"
    assert payload["dialog"]["conversation_id"] == "codex-1"

    # Multiple dialogs enter choose_dialog mode.
    state.handle_key("DOWN")
    action, _ = state.handle_key("R")
    assert action == "continue"
    assert state.mode == "choose_dialog"
    screen = cli._render_reports_screen(state)
    assert "Codex [creator]" in screen
    assert "agy" in screen
    state.handle_key("DOWN")
    action, payload = state.handle_key("ENTER")
    assert action == "resume"
    assert payload["dialog"]["conversation_id"] == "agy-follow"

    # ESC returns to list; n switches to choose_tool.
    state.handle_key("ESC")
    assert state.mode == "list"
    state.handle_key("r")
    state.handle_key("n")
    assert state.mode == "choose_tool"
    state.handle_key("ESC")
    assert state.mode == "list"

    # Zero dialogs falls back to choose_tool with notice; '2' picks agy.
    state.handle_key("DOWN")
    action, _ = state.handle_key("r")
    assert action == "continue"
    assert state.mode == "choose_tool"
    assert "No linked dialog" in cli._render_reports_screen(state)
    action, payload = state.handle_key("2")
    assert action == "new_dialog"
    assert payload["tool"] == "agy"


def test_build_resume_and_new_dialog_commands(tmp_path: Path) -> None:
    import pytest

    assert cli._build_resume_command("codex", "codex-1") == ["codex", "resume", "codex-1"]
    assert cli._build_resume_command("agy", "agy-1") == ["agy", "--conversation", "agy-1"]

    for bad_tool, bad_id in (
        ("other", "abc"),
        ("codex", "   "),
        ("codex", "--exec"),
        ("agy", "abc\x00def"),
        ("agy", "abc\ndef"),
    ):
        with pytest.raises(ValueError):
            cli._build_resume_command(bad_tool, bad_id)

    report = tmp_path / "plan.html"
    assert cli._build_new_dialog_command("codex", report) == [
        "codex",
        f"Work on this Spotter HTML report: {report}",
    ]
    assert cli._build_new_dialog_command("agy", report) == [
        "agy",
        "--prompt-interactive",
        f"Work on this Spotter HTML report: {report}",
    ]


def test_new_agy_dialog_from_codex_report_preserves_codex_resume(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "spotter_home"
    monkeypatch.setenv("SPOTTER_HOME", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    report = cli._default_report_path("roadmap", project_root=repo, home=home)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("<title>Roadmap</title>", encoding="utf-8")

    # Seed report created in Codex with secret discussion history.
    with server() as client:
        opened = client.post(
            "/api/sessions/open",
            json={
                "path": str(report),
                "project": str(repo.resolve()),
                "tool": "codex",
                "conversation_id": "codex-orig-1",
            },
        ).raise_for_status().json()
        client.post(
            f"/api/sessions/{opened['session_id']}/feedback",
            json={"general_message": "secret old chat"},
        ).raise_for_status()

        monkeypatch.setenv("CODEX_THREAD_ID", "codex-orig-1")
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "stale-agy")
        monkeypatch.chdir(repo)
        launched: list[dict] = []

        class _Proc:
            returncode = 0

        def fake_run(cmd, *, cwd=None, env=None, check=False):
            launched.append({"cmd": cmd, "cwd": cwd, "env": env})
            return _Proc()

        monkeypatch.setattr(cli.subprocess, "run", fake_run)
        open_payloads: list[dict] = []

        def fake_http(method, url, *, token=None, payload=None, timeout=5.0):
            open_payloads.append({"method": method, "url": url, "payload": payload})
            return 200, {"url": "http://127.0.0.1:8077/view/x", "has_active_viewers": True}

        monkeypatch.setattr(
            cli, "_ensure_daemon", lambda: {"host": "127.0.0.1", "port": 8077, "token": "tok"}
        )
        monkeypatch.setattr(cli, "_http_json", fake_http)
        monkeypatch.setattr(cli.webbrowser, "open", lambda _url: True)
        monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(
            cli,
            "_run_reports_picker",
            lambda _state: (
                "new_dialog",
                {"report": {"path": str(report), "project": str(repo.resolve())}, "tool": "agy"},
            ),
        )

        assert cli.main(["reports"]) == 0
        assert len(open_payloads) == 1
        assert open_payloads[0]["payload"]["project"] == str(repo.resolve())
        assert "tool" not in open_payloads[0]["payload"]
        assert "conversation_id" not in open_payloads[0]["payload"]
        assert len(launched) == 1
        cmd = launched[0]["cmd"]
        assert cmd[:2] == ["agy", "--prompt-interactive"]
        assert str(report) in cmd[2]
        assert "secret old chat" not in cmd[2]
        assert "codex-orig-1" not in cmd[2]
        assert launched[0]["cwd"] == str(repo.resolve())
        assert "CODEX_THREAD_ID" not in launched[0]["env"]
        assert "ANTIGRAVITY_CONVERSATION_ID" not in launched[0]["env"]

        # When the new agy session opens the report, it joins existing links without replacing Codex creator.
        client.post(
            "/api/sessions/open",
            json={
                "path": str(report),
                "project": str(repo.resolve()),
                "tool": "agy",
                "conversation_id": "agy-new-2",
            },
        ).raise_for_status()

        entries = client.get("/api/reports").raise_for_status().json()["reports"]
        assert len(entries) == 1
        dialogs = entries[0]["dialogs"]
        assert [(d["tool"], d["conversation_id"], d["is_creator"]) for d in dialogs] == [
            ("codex", "codex-orig-1", True),
            ("agy", "agy-new-2", False),
        ]

        # Picker R still offers the original Codex conversation first.
        picker_state = cli._ReportsPickerState(entries, current_project=str(repo.resolve()))
        picker_state.handle_key("R")
        assert picker_state.mode == "choose_dialog"
        action, payload = picker_state.handle_key("ENTER")
        assert action == "resume"
        assert payload["dialog"]["conversation_id"] == "codex-orig-1"


def test_resume_failure_keeps_report_open_and_offers_new_dialog(tmp_path: Path, monkeypatch, capsys) -> None:
    report = tmp_path / "plan.html"
    report.write_text("<title>Plan</title>", encoding="utf-8")
    opened: list[Path] = []
    calls: list[list[str]] = []

    monkeypatch.setattr(cli, "_open_and_show", lambda path, **_kwargs: opened.append(path) or 0)

    def fake_launch(cmd, *, cwd):
        calls.append(cmd)
        return 1 if cmd[:2] == ["codex", "resume"] else 0

    monkeypatch.setattr(cli, "_launch_agent_cli", fake_launch)
    monkeypatch.setattr(cli, "_prompt_fallback_new_dialog", lambda: "agy")
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    payload = {
        "report": {"path": str(report), "project": str(tmp_path)},
        "dialog": {"tool": "codex", "conversation_id": "deleted-id", "project": str(tmp_path)},
    }
    assert cli._handle_report_action("resume", payload) == 0
    assert opened == [report]
    assert calls[0] == ["codex", "resume", "deleted-id"]
    assert calls[1] == ["agy", "--prompt-interactive", f"Work on this Spotter HTML report: {report}"]
    assert "remains open in the browser" in capsys.readouterr().err

    # Cancelling fallback exits cleanly and leaves the report open.
    monkeypatch.setattr(cli, "_prompt_fallback_new_dialog", lambda: None)
    assert cli._handle_report_action("resume", payload) == 0


def test_list_reports_handles_permission_error_on_is_file(tmp_path: Path, monkeypatch) -> None:
    from spotter.models import SessionState

    history = History(tmp_path / "state")
    secret = tmp_path / "secret.html"
    secret.write_text("<title>Secret</title>", encoding="utf-8")
    history.register_report(
        SessionState(session_id=cli._compute_session_id(secret), file_path=secret),
        title="Secret",
        project="/p/spotter",
        now=100.0,
    )

    real_is_file = Path.is_file

    def guarded(self: Path) -> bool:
        if self == secret:
            raise PermissionError("denied")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", guarded)
    items = history.list_reports(limit=None)
    assert len(items) == 1
    assert items[0]["exists"] is False


def test_invalid_stored_conversation_id_falls_back_to_new_dialog(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    report = tmp_path / "plan.html"
    report.write_text("<title>Plan</title>", encoding="utf-8")
    bad_report = {
        "title": "Plan",
        "project": str(tmp_path),
        "path": str(report),
        "tool": "codex",
        "dialogs": [
            {"tool": "codex", "conversation_id": "--exec", "is_creator": True, "last_opened_at": 100.0},
            {"tool": "agy", "conversation_id": "bad\nid", "is_creator": False, "last_opened_at": 90.0},
        ],
        "exists": True,
        "last_opened_at": 100.0,
    }
    assert cli._valid_dialogs(bad_report) == []

    state = cli._ReportsPickerState([bad_report], current_project=str(tmp_path))
    action, _ = state.handle_key("r")
    assert action == "continue"
    assert state.mode == "choose_tool"
    assert "No linked dialog" in cli._render_reports_screen(state)

    # Even direct resume action with an invalid stored ID falls back cleanly instead of raising.
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_open_and_show", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(cli, "_launch_agent_cli", lambda cmd, *, cwd: calls.append(cmd) or 0)
    monkeypatch.setattr(cli, "_prompt_fallback_new_dialog", lambda: "agy")
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    payload = {
        "report": bad_report,
        "dialog": {"tool": "codex", "conversation_id": "--exec", "project": str(tmp_path)},
    }
    assert cli._handle_report_action("resume", payload) == 0
    assert calls == [["agy", "--prompt-interactive", f"Work on this Spotter HTML report: {report}"]]
    assert "Invalid conversation ID" in capsys.readouterr().err


def test_missing_project_dir_does_not_launch_agent_in_wrong_cwd(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    deleted_repo = tmp_path / "deleted_repo"
    report = tmp_path / "plan.html"
    report.write_text("<title>Plan</title>", encoding="utf-8")

    opened: list[Path] = []
    monkeypatch.chdir(repo_a)
    monkeypatch.setattr(cli, "_open_and_show", lambda path, **_kwargs: opened.append(path) or 0)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("agent CLI must not launch")),
    )

    for action, payload in (
        (
            "resume",
            {
                "report": {"path": str(report), "project": str(deleted_repo)},
                "dialog": {"tool": "codex", "conversation_id": "codex-1", "project": str(deleted_repo)},
            },
        ),
        (
            "new_dialog",
            {"report": {"path": str(report), "project": str(deleted_repo)}, "tool": "agy"},
        ),
    ):
        assert cli._handle_report_action(action, payload) == 1
        err = capsys.readouterr().err
        assert "project directory not found" in err
        assert "remains open in the browser" in err
    assert opened == [report, report]
