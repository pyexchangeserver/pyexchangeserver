"""A throwaway local instance of the server, for developing and looking at the web UI.

Run it (from the repository root) under a memory cap so a mistake cannot take the box down::

    systemd-run --user --scope --quiet -p MemoryMax=1G -- \\
        uv run python scripts/web_dev_instance.py

It prints the URLs and two throwaway accounts (``@example.invalid``, new random passwords on
every start), then runs until Ctrl-C / SIGTERM. Ports are high and loopback-only (override with
``--http-port``, ``--web-port``, ``--sink-port``, ``--smtp-port``, ``--msa-port``): by default
EAS/EWS/Autodiscover on http://127.0.0.1:18443, the **web UI on http://127.0.0.1:18444**, the
mail sink on 18025, inbound SMTP on 18026.

What it guarantees (each is a start-up REFUSAL if the final environment breaks it):

* the server runs in a CLEAN environment: nothing from the shell or ``/etc`` leaks in; the
  environment is built here from an explicit list (``build_environment``);
* the database lives under the temp directory (``--dir``, default ``<tmp>/pyx-web-dev``;
  ``/tmp`` on Linux; a directory that
  already has other content is refused unless it carries this script's marker file);
* outbound mail goes ONLY to this script's own SMTP sink on loopback, which files each message
  under ``<dir>/sink/`` and delivers nothing anywhere (the server relays through it with
  STARTTLS; its throwaway CA is the only trust root the server is given);
* rspamd is off; every listener is on ``127.0.0.1`` and none on a standard or live-box port;
* ``PYEXCHANGE_WEB_DEV=1``: the web UI over plain http on loopback (unprefixed, non-Secure
  cookies). Pages need a session: sign in at ``/signin`` with a printed account.

It never reads or copies any other database. Seeded content (two users, a few messages) is
created through ``delivery.deliver``; later web items extend ``seed``.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import trustme
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select

from pyexchangeserver.config import Config
from pyexchangeserver.store import (
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.web.dev import seed_all

LOOPBACK = "127.0.0.1"
MARKER = ".web-dev-instance"
USERS = ("alice@example.invalid", "bob@example.invalid")

#: Ports the live box (or a standard service) uses: never allowed here.
FORBIDDEN_PORTS = frozenset({25, 465, 587, 143, 993, 80, 443, 8443, 8444})


def temp_root() -> Path:
    """The machine's temporary directory (``/tmp`` on Linux): the one place this script may write.

    The safety rule is "never next to real data" (the repo, a home directory, a live database
    path); the temporary directory is that place on every platform, so ``tempfile.gettempdir()``
    names it instead of a literal ``/tmp`` that does not exist on Windows.
    """
    return Path(tempfile.gettempdir()).resolve()


@dataclass(frozen=True)
class Settings:
    directory: Path = field(default_factory=lambda: temp_root() / "pyx-web-dev")
    http_port: int = 18443
    web_port: int = 18444
    sink_port: int = 18025
    smtp_port: int = 18026
    msa_port: int = 18027  # submission; implicit TLS takes msa_port + 1 (unbound without TLS)
    require_totp: bool = False  # PYEXCHANGE_WEB_REQUIRE_TOTP=1 (--require-totp)

    @property
    def database(self) -> Path:
        return self.directory / "web-dev.db"

    @property
    def sink_directory(self) -> Path:
        return self.directory / "sink"

    @property
    def sink_ca(self) -> Path:
        return self.directory / "sink-ca.pem"

    @property
    def web_origin(self) -> str:
        return f"http://{LOOPBACK}:{self.web_port}"


def build_environment(settings: Settings) -> dict[str, str]:
    """The server's ENTIRE environment (``env -i`` plus this list)."""
    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(settings.directory),
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        # The sink's throwaway CA is the only certificate authority the server trusts, so its
        # STARTTLS relay to the sink verifies like production without a code switch.
        "SSL_CERT_FILE": str(settings.sink_ca),
        "PYEXCHANGE_DATABASE_URL": f"sqlite+pysqlite:///{settings.database}",
        "PYEXCHANGE_HTTP_HOST": LOOPBACK,
        "PYEXCHANGE_HTTP_PORT": str(settings.http_port),
        "PYEXCHANGE_SMTP_HOST": LOOPBACK,
        "PYEXCHANGE_SMTP_PORT": str(settings.smtp_port),
        "PYEXCHANGE_MSA_HOST": LOOPBACK,
        "PYEXCHANGE_MSA_SUBMISSION_PORT": str(settings.msa_port),
        "PYEXCHANGE_MSA_SMTPS_PORT": str(settings.msa_port + 1),
        "PYEXCHANGE_SMARTHOST": f"{LOOPBACK}:{settings.sink_port}",
        "PYEXCHANGE_HELO_NAME": "web-dev.invalid",
        "PYEXCHANGE_RSPAMD_URL": "",
        "PYEXCHANGE_LOG_LEVEL": "INFO",
        "PYEXCHANGE_WEB_PORT": str(settings.web_port),
        "PYEXCHANGE_WEB_HOST": LOOPBACK,
        "PYEXCHANGE_WEB_ORIGIN": settings.web_origin,
        "PYEXCHANGE_WEB_DEV": "1",
    }
    if settings.require_totp:
        environment["PYEXCHANGE_WEB_REQUIRE_TOTP"] = "1"
    # Windows cannot start a socket (winsock, hence asyncio) in a process with no SYSTEMROOT.
    if sys.platform == "win32" and "SYSTEMROOT" in os.environ:
        environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return environment


def _port(env: Mapping[str, str], name: str) -> int | None:
    try:
        return int(env.get(name, ""))
    except ValueError:
        return None


def refusals(env: Mapping[str, str]) -> list[str]:
    """Why this environment must not be started (empty when it is safe).

    Judged on the FINAL environment the server would get, so an override cannot slip past.
    """
    problems: list[str] = []
    url = env.get("PYEXCHANGE_DATABASE_URL", "")
    prefix = "sqlite+pysqlite:///"
    if not url.startswith(prefix):
        problems.append("the database must be a SQLite file")
    else:
        database = Path(url[len(prefix) :]).resolve()
        if not database.is_absolute() or temp_root() not in database.parents:
            problems.append(f"the database must be under the temp directory ({temp_root()})")
    for name in ("HTTP_HOST", "SMTP_HOST", "MSA_HOST", "WEB_HOST"):
        if env.get(f"PYEXCHANGE_{name}") != LOOPBACK:
            problems.append(f"PYEXCHANGE_{name} must be {LOOPBACK}")
    ports: dict[str, int | None] = {
        name: _port(env, f"PYEXCHANGE_{name}")
        for name in (
            "HTTP_PORT",
            "SMTP_PORT",
            "MSA_SUBMISSION_PORT",
            "MSA_SMTPS_PORT",
            "WEB_PORT",
        )
    }
    for name, port in ports.items():
        if port is None or not 1024 < port < 65536 or port in FORBIDDEN_PORTS:
            problems.append(f"PYEXCHANGE_{name} must be a non-standard port above 1024")
    smarthost = env.get("PYEXCHANGE_SMARTHOST", "")
    host, _, sink = smarthost.partition(":")
    if host != LOOPBACK or not sink.isdigit() or int(sink) in FORBIDDEN_PORTS:
        problems.append(f"PYEXCHANGE_SMARTHOST must be this script's sink on {LOOPBACK}:<port>")
    if env.get("PYEXCHANGE_RSPAMD_URL", "") != "":
        problems.append("PYEXCHANGE_RSPAMD_URL must be empty (rspamd off)")
    if env.get("PYEXCHANGE_WEB_DEV") != "1":
        problems.append("PYEXCHANGE_WEB_DEV must be 1")
    if any(key.startswith("PYEXCHANGE_TLS") for key in env):
        problems.append("no TLS certificate: the instance speaks http on loopback")
    for key, value in env.items():
        if key.startswith("PYEXCHANGE_") and key.endswith("_HOST") and not _is_loopback(value):
            problems.append(f"{key} must be a loopback address")
    seen = [p for p in ports.values() if p is not None] + ([int(sink)] if sink.isdigit() else [])
    if len(seen) != len(set(seen)):
        problems.append("every listener needs its own port")
    # The server itself must accept this combination (web dev, loopback, http origin).
    config = Config(
        web_port=ports["WEB_PORT"],
        web_host=(env.get("PYEXCHANGE_WEB_HOST", ""),),
        web_origin=env.get("PYEXCHANGE_WEB_ORIGIN"),
        web_dev=env.get("PYEXCHANGE_WEB_DEV") == "1",
    )
    problems.extend(config.web_startup_errors())
    return problems


def _is_loopback(value: str) -> bool:
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def prepare_directory(directory: Path) -> None:
    """Make ``directory`` (under the temp directory) empty and marked; refuse anything else."""
    directory = directory.resolve()
    if directory == temp_root() or temp_root() not in directory.parents:
        raise SystemExit(f"refusing: {directory} is not a directory under {temp_root()}")
    if directory.exists():
        if any(directory.iterdir()) and not (directory / MARKER).exists():
            raise SystemExit(f"refusing: {directory} has content that is not a previous instance")
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    (directory / MARKER).write_text("created by scripts/web_dev_instance.py\n", encoding="utf-8")


# --------------------------------------------------------------------------------------------
# The SMTP sink
# --------------------------------------------------------------------------------------------


class SinkHandler:
    """Files each message it is given under ``directory`` and delivers nothing."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.count = 0

    async def handle_DATA(  # noqa: N802 - aiosmtpd's name
        self, _server: SMTP, _session: SmtpSession, envelope: Envelope
    ) -> str:
        self.count += 1
        name = f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{self.count:04d}.eml"
        head = f"X-Sink-From: {envelope.mail_from}\r\nX-Sink-To: {', '.join(envelope.rcpt_tos)}\r\n"
        content = envelope.original_content or envelope.content or b""
        if isinstance(content, str):
            content = content.encode("utf-8", "surrogateescape")
        (self.directory / name).write_bytes(head.encode() + content)
        return "250 filed in the dev sink"


def start_sink(settings: Settings) -> Controller:
    """The loopback sink with STARTTLS (the server relays with STARTTLS, no way to turn it off).

    Its certificate comes from a throwaway CA written to ``settings.sink_ca``; only the server
    process of this instance trusts it (``SSL_CERT_FILE``).
    """
    settings.sink_directory.mkdir(parents=True, exist_ok=True)
    ca = trustme.CA()
    ca.cert_pem.write_to_path(str(settings.sink_ca))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert(LOOPBACK).configure_cert(context)
    controller = Controller(
        SinkHandler(settings.sink_directory),
        hostname=LOOPBACK,
        port=settings.sink_port,
        tls_context=context,
    )
    controller.start()
    return controller


# --------------------------------------------------------------------------------------------
# Seeding
# --------------------------------------------------------------------------------------------


def seed(settings: Settings) -> dict[str, str]:
    """Create the database, two users and each app's fixtures; returns ``{address: password}``.

    The fixtures come from ``pyexchangeserver.web.dev`` (one module per app, each filled in by
    its app).
    """
    engine = create_db_engine(f"sqlite+pysqlite:///{settings.database}")
    try:
        init_schema(engine)
        factory = create_session_factory(engine)
        passwords = {address: secrets.token_urlsafe(9) for address in USERS}
        with session_scope(factory) as session:
            users = {
                address: create_user(
                    session, address, password, display_name=address.split("@", 1)[0].title()
                )
                for address, password in passwords.items()
            }
            for address, user in users.items():
                mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
                assert mailbox is not None
                peer = USERS[1] if address == USERS[0] else USERS[0]
                seed_all(session, mailbox, address=address, peer=peer)
        return passwords
    finally:
        engine.dispose()


# --------------------------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------------------------


def wait_for_port(port: int, process: subprocess.Popen[bytes], timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            with socket.create_connection((LOOPBACK, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def parse_args(argv: Sequence[str] | None) -> Settings:
    defaults = Settings()
    parser = argparse.ArgumentParser(description="Throwaway local instance for the web UI.")
    parser.add_argument("--dir", type=Path, default=defaults.directory)
    parser.add_argument("--http-port", type=int, default=defaults.http_port)
    parser.add_argument("--web-port", type=int, default=defaults.web_port)
    parser.add_argument("--sink-port", type=int, default=defaults.sink_port)
    parser.add_argument("--smtp-port", type=int, default=defaults.smtp_port)
    parser.add_argument("--msa-port", type=int, default=defaults.msa_port)
    parser.add_argument(
        "--require-totp",
        action="store_true",
        help="PYEXCHANGE_WEB_REQUIRE_TOTP=1: a user without two-step is sent to set it up",
    )
    args = parser.parse_args(argv)
    return Settings(
        directory=args.dir,
        http_port=args.http_port,
        web_port=args.web_port,
        sink_port=args.sink_port,
        smtp_port=args.smtp_port,
        msa_port=args.msa_port,
        require_totp=args.require_totp,
    )


def main(argv: Sequence[str] | None = None) -> int:
    settings = parse_args(argv)
    env = build_environment(settings)
    problems = refusals(env)
    if problems:
        print("refusing to start:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 2
    prepare_directory(settings.directory)
    passwords = seed(settings)
    sink = start_sink(settings)
    process = subprocess.Popen(
        [sys.executable, "-m", "pyexchangeserver"],
        env=env,
        cwd=settings.directory,
    )

    def stop(_signum: int, _frame: object) -> None:
        process.terminate()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    if hasattr(signal, "SIGBREAK"):  # Windows: the only signal one process can send another
        signal.signal(signal.SIGBREAK, stop)
    try:
        if not wait_for_port(settings.web_port, process):
            print("the server did not come up", file=sys.stderr)
            process.terminate()
            return 1
        print(f"web UI:  {settings.web_origin}/")
        print(f"EAS/EWS: http://{LOOPBACK}:{settings.http_port}/  (plain http, loopback only)")
        print(f"mail sink: {settings.sink_directory}  (nothing leaves this machine)")
        print(f"sign in at {settings.web_origin}/signin with one of these accounts")
        print("accounts (throwaway; new on every start):")
        for address, password in passwords.items():
            print(f"  {address}  {password}")
        print(
            f"{USERS[0]} is the admin ({settings.web_origin}/admin): it asks for two-step, so run"
        )
        print(f"  uv run python scripts/web_dev_totp.py enable {USERS[0]}  (then `code` for codes)")
        sys.stdout.flush()
        return process.wait()
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
        sink.stop()


if __name__ == "__main__":
    raise SystemExit(main())
