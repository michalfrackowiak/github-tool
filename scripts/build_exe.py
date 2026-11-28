"""Build a single-file Windows executable for the local GitHub-Tool web UI.

Usage: python scripts/build_exe.py
Output: dist/github-tool-web.exe

The executable contains the Python runtime, the application package, the Jinja
templates, and the CSS. It writes only to the normal database location
(``~/.github-tool`` by default) and opens the UI on ``127.0.0.1``.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
NAME = "github-tool-web"


def build() -> int:
    try:
        import PyInstaller  # noqa: F401 - availability check only
    except ImportError:
        print(
            "PyInstaller is missing. Install build tooling with:\n"
            "  python -m pip install -e '.[exe]'",
            file=sys.stderr,
        )
        return 1

    sep = os.pathsep
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--name",
        NAME,
        "--collect-submodules",
        "uvicorn",
        "--collect-data",
        "certifi",
        "--add-data",
        f"{ROOT / 'github_tool' / 'web' / 'templates'}{sep}github_tool/web/templates",
        "--add-data",
        f"{ROOT / 'github_tool' / 'web' / 'static'}{sep}github_tool/web/static",
        str(ROOT / "github_tool" / "launcher.py"),
    ]
    result = subprocess.call(command, cwd=ROOT)
    if result == 0:
        print(f"Built: {ROOT / 'dist' / (NAME + '.exe')}")
    return result


if __name__ == "__main__":
    raise SystemExit(build())
