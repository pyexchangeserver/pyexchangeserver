"""``python -m pyxops.notify --title T --message M [--priority P] [--tags X]``: one ntfy message
from shell scripts. Exit 0 whether or not delivery worked (an alert failing must never fail a
deploy); a delivery problem is only logged."""

from __future__ import annotations

import argparse
import sys

from .common import Redactor, Settings, load_secrets, log, send_ntfy


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyxops.notify")
    parser.add_argument("--title", required=True)
    parser.add_argument("--message", required=True)
    parser.add_argument("--priority", default="default")
    parser.add_argument("--tags", default="")
    args = parser.parse_args(argv)
    secrets = load_secrets(Settings.from_env())
    redact = Redactor(secrets.values())
    if not secrets.ntfy_url:
        log("no ntfy URL configured; not sending", redact=redact)
        return 0
    sent = send_ntfy(
        secrets.ntfy_url,
        args.title,
        args.message,
        priority=args.priority,
        tags=args.tags,
        redact=redact,
    )
    log("notification sent" if sent else "notification NOT sent", redact=redact)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
