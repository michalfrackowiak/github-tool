"""Phase 22.6: benchmark the heavy web views against any local index DB.

Prints the per-view timing table (cold = forced recompute via ``?refresh=1``,
warm = repeat click answered from the view cache) for the same routes the
Phase 22 baseline measured. Read-only with respect to the index: the only
writes are ``view_cache`` entries, and a concurrent crawl can keep writing to
the database — WAL mode lets the timing reads proceed alongside it.

Usage::

    python scripts/benchmark_views.py [--db PATH] [--rounds N] [--label TEXT]

Defaults to ``GITHUB_TOOL_DB`` (or the built-in default DB) in offline mode.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any

# Offline mode and the target DB must be set before anything imports
# github_tool.config, so the environment is written here, not in the shell.
ROUTES: tuple[tuple[str, str], ...] = (
    ("/trends", "trends"),
    ("/views/languages", "views/languages"),
    ("/views/new", "views/new"),
    ("/views/compare", "views/compare"),
    ("/leaderboards", "leaderboards"),
    ("/keywords", "keywords"),
    ("/hf", "hf index"),
    ("/hf/trends", "hf trends"),
    ("/export.csv?trends=1", "export.csv (default trends)"),
)


def benchmark(db: str, rounds: int) -> list[dict[str, Any]]:
    os.environ["GITHUB_TOOL_DB"] = db
    os.environ["GITHUB_TOOL_OFFLINE"] = "1"
    from fastapi.testclient import TestClient

    from github_tool.web.app import create_app

    app = create_app(start_prewarm=False)
    results: list[dict[str, Any]] = []
    with TestClient(app) as client:
        for url, label in ROUTES:
            cold_times = []
            warm_times = []
            for _ in range(max(rounds, 1)):
                start = time.perf_counter()
                response = client.get(f"{url}{'&' if '?' in url else '?'}refresh=1")
                cold = (time.perf_counter() - start) * 1000
                assert response.status_code == 200, (url, response.status_code)
                start = time.perf_counter()
                response = client.get(url)
                warm = (time.perf_counter() - start) * 1000
                assert response.headers.get("x-cache") == "hit", url
                cold_times.append(cold)
                warm_times.append(warm)
            results.append(
                {
                    "route": url,
                    "label": label,
                    "cold_ms": min(cold_times),
                    "warm_ms": min(warm_times),
                }
            )
    return results


def print_table(results: list[dict[str, Any]], label: str) -> None:
    print(f"\n=== {label} ===")
    print(f"{'route':38} {'cold (recompute)':>18} {'warm (repeat click)':>21}")
    print("-" * 80)
    for row in results:
        print(
            f"{row['route']:38} {row['cold_ms']:>15.0f} ms {row['warm_ms']:>18.0f} ms"
        )
    print("-" * 80)
    worst_warm = max(row["warm_ms"] for row in results)
    print(
        f"worst warm repeat click: {worst_warm:.0f} ms (target: <= 50 ms server-side)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--db",
        default=os.environ.get("GITHUB_TOOL_DB")
        or str(__import__("pathlib").Path.home() / ".github-tool" / "github-tool.db"),
        help="Path to the SQLite database to time against",
    )
    parser.add_argument("--rounds", type=int, default=2, help="Timed rounds per route")
    parser.add_argument("--label", default="view timings", help="Table heading")
    args = parser.parse_args(argv)
    results = benchmark(args.db, args.rounds)
    print_table(results, args.label)
    return 0


if __name__ == "__main__":
    sys.exit(main())
