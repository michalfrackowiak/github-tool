"""Standalone launcher for the local web UI.

This is the entry point bundled into the Windows ``.exe``. It keeps the UI on
loopback, picks a usable port, and reads an already-configured GitHub token
from ``gh`` in-process without printing or writing it anywhere.
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import webbrowser


HOST = "127.0.0.1"
DEFAULT_PORT = 8000
_BROWSER_DELAY = 1.0


def configured_port() -> int:
    """Return the requested port, falling back to 8000 for invalid values."""
    raw = os.environ.get("GITHUB_TOOL_PORT", "").strip()
    try:
        port = int(raw) if raw else DEFAULT_PORT
    except ValueError:
        return DEFAULT_PORT
    return port if 1 <= port <= 65535 else DEFAULT_PORT


def free_port(preferred: int) -> int:
    """Prefer ``preferred``; otherwise ask the OS for any free loopback port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((HOST, preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        return int(probe.getsockname()[1])


def load_gh_token() -> bool:
    """Copy a token from ``gh auth token`` into this process only.

    The token is never printed, logged, or persisted. Existing environment
    configuration takes precedence, and a missing/failing ``gh`` CLI simply
    leaves the app unauthenticated.
    """
    if os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"):
        return False
    try:
        result = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    token = (result.stdout or "").strip() if result.returncode == 0 else ""
    if not token:
        return False
    os.environ["GITHUB_TOKEN"] = token
    return True


def _load_app():
    from github_tool.web.app import app

    return app


def _open_browser(url: str) -> None:
    threading.Timer(_BROWSER_DELAY, lambda: webbrowser.open(url)).start()


def main() -> int:
    load_gh_token()
    port = free_port(configured_port())
    url = f"http://{HOST}:{port}/"
    print(f"GitHub-Tool web UI: {url}")
    print("Press Ctrl+C to quit.")
    _open_browser(url)
    import uvicorn

    uvicorn.run(_load_app(), host=HOST, port=port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
