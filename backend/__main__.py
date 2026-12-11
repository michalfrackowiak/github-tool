"""``python -m backend <role>`` — the one entry point for all backend roles.

Roles and ownership (see docs/backend-architecture.md):

- ``producer``  backend/producer.py  — plans profiles into page tasks
- ``worker``    backend/worker.py    — crawls GitHub, writes Redis
- ``exporter``  backend/exporter.py  — merges Redis into db/ (other agent)
- ``admin``     backend/admin/app.py — FastAPI panel (other agent)
- ``rebuild``   backend/rebuild.py   — rebuilds the local DB (other agent)

The three other agents' roles are dispatched by import when their modules
exist, and fail with a NotImplementedError that names the owner when they do
not — a clear pointer beats a confusing ImportError at 2 a.m.
"""

from __future__ import annotations

import argparse
import sys


ROLES = ("producer", "worker", "exporter", "admin", "rebuild")


def default_worker_id() -> str:
    import os
    import socket

    return f"{socket.gethostname()}:{os.getpid()}"


def _run_exporter(argv: list[str]) -> int:
    """Owned by the exporter agent's module; dispatch when it lands."""
    try:
        from backend.exporter import main as exporter_main
    except ImportError:
        raise NotImplementedError(
            "the 'exporter' role is owned by backend/exporter.py "
            "(exporter agent) — module not present yet"
        ) from None
    return exporter_main(argv)


def _run_admin(argv: list[str]) -> int:
    try:
        from backend.admin.app import main as admin_main
    except ImportError:
        raise NotImplementedError(
            "the 'admin' role is owned by backend/admin/app.py "
            "(admin panel agent) — module not present yet"
        ) from None
    return admin_main(argv)


def _run_rebuild(argv: list[str]) -> int:
    try:
        from backend.rebuild import main as rebuild_main
    except ImportError:
        raise NotImplementedError(
            "the 'rebuild' role is owned by backend/rebuild.py "
            "(rebuild agent) — module not present yet"
        ) from None
    return rebuild_main(argv)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="python -m backend",
        description="Standalone crawler backend (queue-based, no web app).",
    )
    parser.add_argument("role", choices=ROLES, help="which role to run")
    parser.add_argument(
        "--worker-id", default=None,
        help="worker identity for leases/heartbeats (default hostname:pid)",
    )
    parser.add_argument(
        "--profile", action="append", default=[],
        help="producer only: seed a crawl.plan task for this profile (repeatable)",
    )
    # Role-specific flags must not be silently discarded: `worker --profile`
    # doing nothing would be a confusing no-op, so anything unparsed is an
    # error, not a remainder.
    args, rest = parser.parse_known_args(argv)
    if rest:
        parser.error(
            f"unrecognized arguments for role '{args.role}': {' '.join(rest)}"
        )
    role_args = []

    if args.role == "producer":
        from backend.producer import main as producer_main

        producer_argv: list[str] = []
        for profile in args.profile:
            producer_argv += ["--profile", profile]
        return producer_main(producer_argv or None)
    if args.role == "worker":
        from backend.worker import main as worker_main

        worker_argv = []
        if args.worker_id:
            worker_argv += ["--worker-id", args.worker_id]
        return worker_main(worker_argv or None)
    if args.role == "exporter":
        return _run_exporter(role_args)
    if args.role == "admin":
        return _run_admin(role_args)
    return _run_rebuild(role_args)


if __name__ == "__main__":
    raise SystemExit(main())
