"""The monitor's maintenance window: ``deploy.sh`` switches it on around a restart so the planned
outage does not page anyone, and off again (or it expires by itself).

    python -m pyxops.maintenance on 15 deploy      # 15 minutes
    python -m pyxops.maintenance off
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from .common import Settings, atomic_write_json, read_json


def path(settings: Settings) -> Path:
    return settings.state_dir / "maintenance.json"


def turn_on(settings: Settings, minutes: float, reason: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    atomic_write_json(path(settings), {"until": now + minutes * 60, "reason": reason[:80]})


def turn_off(settings: Settings) -> None:
    path(settings).unlink(missing_ok=True)


def active(settings: Settings, now: float | None = None) -> str | None:
    """The reason if a maintenance window is open (and not expired), else None."""
    now = time.time() if now is None else now
    data = read_json(path(settings))
    if (
        isinstance(data, dict)
        and isinstance(data.get("until"), (int, float))
        and data["until"] > now
    ):
        return str(data.get("reason", "maintenance"))
    return None


def main(argv: list[str]) -> int:
    settings = Settings.from_env()
    if argv[:1] == ["on"]:
        turn_on(
            settings,
            float(argv[1]) if len(argv) > 1 else 15,
            argv[2] if len(argv) > 2 else "maintenance",
        )
        return 0
    if argv[:1] == ["off"]:
        turn_off(settings)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
