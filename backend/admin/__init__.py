"""Admin panel package for the crawler backend (docs/backend-architecture.md).

``create_admin`` is the factory other modules (backend/__main__.py) import;
``keywords_ext`` is the planning merge the producer reads custom keywords
through.
"""

from __future__ import annotations

from .app import create_admin, main

__all__ = ["create_admin", "main"]
