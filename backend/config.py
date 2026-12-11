"""Backend configuration.

Everything is environment-overridable so the four roles (producer, worker,
exporter, admin) can run on one laptop or spread across machines without code
changes. Secrets are never stored here — GitHub tokens stay in the local
accounts table, and both brokers run loopback by default.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os


REPO_ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


@dataclass(frozen=True)
class BackendConfig:
    """One frozen object per process; roles read only the fields they need."""

    rabbit_url: str = field(default_factory=lambda: _env(
        "CRAWLER_RABBIT_URL", "amqp://guest:guest@localhost:5672/%2F"))
    rabbit_mgmt_url: str = field(default_factory=lambda: _env(
        "CRAWLER_RABBIT_MGMT", "http://localhost:15672"))
    redis_url: str = field(default_factory=lambda: _env(
        "CRAWLER_REDIS_URL", "redis://localhost:6379/0"))
    admin_port: int = field(default_factory=lambda: int(_env(
        "CRAWLER_ADMIN_PORT", "8500")))
    # The exported, metadata-only DB inside the repository (committed so a
    # clone carries the collected data).
    db_path: Path = field(default_factory=lambda: Path(_env(
        "CRAWLER_DB_PATH", str(REPO_ROOT / "db" / "github-tool.db"))))
    # The working database the github_tool library also uses (accounts
    # registry, full history with README text). Never committed.
    local_db: Path = field(default_factory=lambda: Path(_env(
        "CRAWLER_LOCAL_DB", str(Path.home() / ".github-tool" / "github-tool.db"))))
    readme_dir: Path = field(default_factory=lambda: Path(_env(
        "CRAWLER_README_DIR", str(REPO_ROOT / "db" / "readmes"))))
    worker_max_pages: int = field(default_factory=lambda: int(_env(
        "CRAWLER_WORKER_MAX_PAGES", "3")))
    lease_ttl_s: int = field(default_factory=lambda: int(_env(
        "CRAWLER_LEASE_TTL", "120")))
    # 0 = run one export pass and exit (cron-friendly); >0 = loop.
    export_interval_s: int = field(default_factory=lambda: int(_env(
        "CRAWLER_EXPORT_INTERVAL", "0")))


def load() -> BackendConfig:
    return BackendConfig()
