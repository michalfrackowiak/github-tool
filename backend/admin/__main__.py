"""Direct entry: python -m backend.admin — same as `python -m backend admin`
once the core dispatcher wires it; kept so the panel is runnable on its own."""

from __future__ import annotations

from backend.admin.app import main

if __name__ == "__main__":
    main()
