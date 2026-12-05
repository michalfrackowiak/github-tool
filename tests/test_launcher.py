"""Tests for the standalone web-UI launcher used by the Windows executable."""

from __future__ import annotations

import socket
import subprocess

from github_tool import launcher


def test_configured_port_defaults_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOOL_PORT", raising=False)
    assert launcher.configured_port() == launcher.DEFAULT_PORT

    monkeypatch.setenv("GITHUB_TOOL_PORT", "9123")
    assert launcher.configured_port() == 9123

    monkeypatch.setenv("GITHUB_TOOL_PORT", "not-a-port")
    assert launcher.configured_port() == launcher.DEFAULT_PORT

    monkeypatch.setenv("GITHUB_TOOL_PORT", "70000")
    assert launcher.configured_port() == launcher.DEFAULT_PORT


def test_free_port_prefers_available_port():
    assert launcher.free_port(18765) == 18765


def test_free_port_falls_back_when_busy():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        chosen = launcher.free_port(port)
        assert chosen != port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
            check.bind(("127.0.0.1", chosen))


def test_load_gh_token_from_cli(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(args)
        assert kwargs["capture_output"] is True
        assert "shell" not in kwargs
        return subprocess.CompletedProcess(
            args, 0, stdout="super-secret-token\n", stderr=""
        )

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    assert launcher.load_gh_token() is True
    assert calls == [["gh", "auth", "token"]]
    assert launcher.os.environ["GITHUB_TOKEN"] == "super-secret-token"
    captured = capsys.readouterr()
    assert "super-secret-token" not in captured.out + captured.err


def test_load_gh_token_skips_existing_env(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "from-env")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def fail_run(*args, **kwargs):
        raise AssertionError(
            "gh should not be called when a token is already configured"
        )

    monkeypatch.setattr(launcher.subprocess, "run", fail_run)
    assert launcher.load_gh_token() is False


def test_load_gh_token_handles_cli_failure(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="not logged in")

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    assert launcher.load_gh_token() is False
    assert "GITHUB_TOKEN" not in launcher.os.environ


def test_main_binds_loopback_and_opens_browser(monkeypatch, capsys):
    import uvicorn

    sentinel = object()
    seen: dict[str, object] = {}

    monkeypatch.setattr(launcher, "load_gh_token", lambda: True)
    monkeypatch.setattr(launcher, "free_port", lambda preferred: preferred)
    monkeypatch.setenv("GITHUB_TOOL_PORT", "8765")
    monkeypatch.setattr(launcher, "_load_app", lambda: sentinel)
    monkeypatch.setattr(launcher, "_open_browser", lambda url: seen.update(url=url))
    monkeypatch.setattr(
        uvicorn,
        "run",
        lambda app, **kwargs: seen.update(app=app, **kwargs),
    )

    assert launcher.main() == 0
    assert seen["app"] is sentinel
    assert seen["host"] == "127.0.0.1"
    assert seen["port"] == 8765
    assert seen["url"] == "http://127.0.0.1:8765/"
    assert "http://127.0.0.1:8765/" in capsys.readouterr().out
