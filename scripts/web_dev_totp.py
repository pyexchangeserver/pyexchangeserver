"""Two-step sign-in on the throwaway web instance (``scripts/web_dev_instance.py``), for the
browser check. Only the instance's own database under /tmp is ever opened::

    uv run python scripts/web_dev_totp.py enable alice@example.invalid
    uv run python scripts/web_dev_totp.py code alice@example.invalid

``enable`` turns two-step on for the user (as if the setup page had been completed) and prints the
secret and the ten recovery codes. ``code`` prints the code an authenticator app would show now
for the user's stored secret: the one for the current 30-second step, or the next one when the
current step's code was already used (a code works once; the server accepts one step ahead).
For the real setup page, sign in and open /settings/two-step: its QR code and secret are live.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pyexchangeserver.store import (
    WebTotp,
    create_db_engine,
    create_session_factory,
    session_scope,
    user_by_address,
)
from pyexchangeserver.web.core import totp
from pyexchangeserver.web.core.twostep import enable_two_step

MARKER = ".web-dev-instance"
DEFAULT_DIRECTORY = Path(tempfile.gettempdir()) / "pyx-web-dev"


def open_factory(directory: Path):  # noqa: ANN201 - a sessionmaker
    directory = directory.resolve()
    if (
        Path(tempfile.gettempdir()).resolve() not in directory.parents
        or not (directory / MARKER).exists()
    ):
        raise SystemExit(
            f"refusing: {directory} is not a web dev instance under the temp directory"
        )
    database = directory / "web-dev.db"
    if not database.exists():
        raise SystemExit(f"no database at {database} (start scripts/web_dev_instance.py first)")
    return create_session_factory(create_db_engine(f"sqlite+pysqlite:///{database}"))


def command_enable(directory: Path, address: str) -> int:
    factory = open_factory(directory)
    secret = totp.new_secret()
    # Set up two minutes ago: the code that confirms a setup can never sign in, and the codes
    # `code` prints must belong to a newer step.
    earlier = datetime.now(UTC) - timedelta(minutes=2)
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        if user is None:
            print(f"no such user: {address}", file=sys.stderr)
            return 1
        codes = enable_two_step(
            session, user.id, secret, totp.code_for_step(secret, totp.step_at(earlier)), earlier
        )
    if codes is None:
        print("two-step is already on for that user", file=sys.stderr)
        return 1
    print(f"two-step on for {address}\nsecret: {secret}\nrecovery codes:")
    for code in codes:
        print(f"  {code}")
    return 0


def command_code(directory: Path, address: str) -> int:
    factory = open_factory(directory)
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        row = session.get(WebTotp, user.id) if user is not None else None
        if row is None:
            print(f"two-step is not on for {address}", file=sys.stderr)
            return 1
        step = totp.step_at(datetime.now(UTC))
        if row.last_used_step >= step:
            step = row.last_used_step + 1
        if step > totp.step_at(datetime.now(UTC)) + totp.WINDOW:
            print(
                "this step's code was already used; wait for the next 30 seconds", file=sys.stderr
            )
            return 1
        print(totp.code_for_step(row.secret, step))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Two-step sign-in on the throwaway web dev instance."
    )
    parser.add_argument("command", choices=("enable", "code"))
    parser.add_argument("address")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIRECTORY)
    args = parser.parse_args(argv)
    run = command_enable if args.command == "enable" else command_code
    return run(args.dir, args.address)


if __name__ == "__main__":
    raise SystemExit(main())
