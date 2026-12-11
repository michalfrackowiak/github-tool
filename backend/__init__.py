"""Standalone crawler backend: producer, workers, exporter, admin panel.

The backend runs on its own against RabbitMQ + Redis (see docker-compose.yml)
and never requires the github-tool web app. It imports the github_tool
package as a library for the GitHub client, the keyword map, and the SQLite
schema. The architecture contract — queue bodies, Redis keys, module
ownership — lives in docs/backend-architecture.md and every module here must
agree with it.
"""

from __future__ import annotations
