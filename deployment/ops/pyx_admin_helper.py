#!/usr/bin/env python3
"""pyx-admin-helper: the small root service behind the web admin panel.

The mail server runs sandboxed and (soon) unprivileged; the few things the admin panel must do on
the box (restart the server safely, turn rspamd or the monitor on, write the backup and alert
settings, read the journal) are done here, by a separate root process the server can only reach
over a socket.

Rules this file keeps (the tests pin each one):

* standard library only, so it runs from a bare ``/usr/bin/python3`` and can never be broken by a
  rollback of the checkout (``install.sh`` copies it to ``/usr/local/lib/pyx-ops``);
* socket-activated: systemd passes the listening socket as fd 3 (``LISTEN_FDS``); ``--socket PATH``
  makes its own socket (tests);
* one JSON request per connection, size- and time-limited: ``{"verb": "...", "args": {...}}``; the
  reply is one JSON object, ``{"ok": bool, "error": code, "message": text, "data": {...}}``;
* a fixed verb table; each verb has a strict schema (enumerations, bounded integers, strings that
  must match a pattern in full; unknown or missing fields are refused). No argument is ever a path,
  a command or a shell string; ``subprocess`` is always called with a list and never with a shell;
* the peer's uid (``SO_PEERCRED``) must be in the allowed list;
* every call is logged (verb, peer, outcome, time) to stderr, i.e. the journal; argument values and
  results are never logged, because they carry keys and passwords.

Every path and binary can be overridden with a ``PYX_HELPER_*`` variable (see :func:`load_config`);
production uses the defaults, the tests point them at scratch directories and shims.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

MAX_REQUEST_BYTES = 8192
READ_TIMEOUT_S = 5.0
MAX_CONNECTIONS = 8
ENV_PREFIX = "PYX_HELPER_"

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Config:
    etc_dir: Path = Path("/etc/pyexchangeserver")
    backup_dir: Path = Path("/etc/pyexchangeserver/backup")
    litestream_bin: Path = Path("/usr/local/bin/litestream")
    env_file: Path = Path("/etc/pyexchangeserver/pyexchange.env")
    rspamd_password_file: Path = Path("/etc/pyexchangeserver/rspamd-controller.password")
    #: installed by ``install.sh`` with its ``local.d`` and ``unbound`` files; never run from the
    #: checkout, which the server can write
    rspamd_script: Path = Path("/usr/local/lib/pyx-ops/rspamd/run_rspamd_docker.sh")
    state_dir: Path = Path("/var/lib/pyx-admin-helper")
    monitor_state_dir: Path = Path("/var/lib/pyx-monitor")
    #: absolute, always: the helper's PATH is never searched, so nothing a less trusted process can
    #: write is ever run as root
    systemctl: str = "/usr/bin/systemctl"
    docker: str = "/usr/bin/docker"
    journalctl: str = "/usr/bin/journalctl"
    bash: str = "/usr/bin/bash"
    #: where a relative ``PYEXCHANGE_DATABASE_URL`` in the env file starts (a database, never code)
    app_dir: Path = Path("/opt/pyexchangeserver")
    #: the server's state; holds ``pyexchange.db`` when the env file names no database
    data_dir: Path = Path("/var/lib/pyexchange")
    #: the server's database, when not read from ``PYEXCHANGE_DATABASE_URL`` in ``env_file``
    database: Path | None = None
    server_unit: str = "pyexchangeserver"
    probe_host: str = "127.0.0.1"
    #: the port the restarted server must answer on (SMTP; always on)
    probe_port: int = 25
    restart_wait_s: float = 60.0
    poll_interval_s: float = 1.0
    #: uids allowed to call (comma separated in PYX_HELPER_ALLOWED_UIDS)
    allowed_uids: tuple[int, ...] = (0,)
    #: the ntfy test message and the dead-man ping go out with this timeout
    http_timeout_s: float = 15.0

    @property
    def s3_env(self) -> Path:
        return self.backup_dir / "s3.env"

    @property
    def ntfy_env(self) -> Path:
        return self.backup_dir / "ntfy.env"

    @property
    def monitor_env(self) -> Path:
        """``PYX_OPS_*`` for the monitor's unit (``EnvironmentFile=``): the host names it probes."""
        return self.backup_dir / "monitor.env"

    @property
    def ssec_key(self) -> Path:
        return self.backup_dir / "ssec.key"

    @property
    def restart_state(self) -> Path:
        return self.state_dir / "restart.json"

    @property
    def anchor_file(self) -> Path:
        """The audit log's anchors: ``<id> <hash> <time>`` lines, appended, never rewritten."""
        return self.state_dir / "audit-anchors.log"


def load_config(environ: dict[str, str] | None = None) -> Config:
    environ = dict(os.environ) if environ is None else environ
    values: dict[str, Any] = {}
    for name, typ in (
        ("etc_dir", Path),
        ("backup_dir", Path),
        ("litestream_bin", Path),
        ("env_file", Path),
        ("rspamd_password_file", Path),
        ("rspamd_script", Path),
        ("state_dir", Path),
        ("monitor_state_dir", Path),
        ("systemctl", str),
        ("docker", str),
        ("journalctl", str),
        ("bash", str),
        ("app_dir", Path),
        ("data_dir", Path),
        ("database", Path),
        ("server_unit", str),
        ("probe_host", str),
        ("probe_port", int),
        ("restart_wait_s", float),
        ("poll_interval_s", float),
        ("http_timeout_s", float),
    ):
        raw = environ.get(ENV_PREFIX + name.upper())
        if raw:
            values[name] = typ(raw)
    raw = environ.get(ENV_PREFIX + "ALLOWED_UIDS")
    if raw:
        values["allowed_uids"] = tuple(int(x) for x in raw.split(",") if x.strip())
    return Config(**values)


# --------------------------------------------------------------------------- #
# the request schema
# --------------------------------------------------------------------------- #

HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOST = rf"{HOST_LABEL}(?:\.{HOST_LABEL}){{0,10}}"
#: an https URL: host[:port] and an optional path of safe segments (never ``..``, a query, a
#: fragment)
HOST_RE = re.compile(HOST)
#: printable ASCII only (no control character, so never a header split or a second line)
PRINTABLE_RE = re.compile(r"[ -~]{1,300}")
NTFY_PRIORITIES = ("min", "low", "default", "high", "urgent")
URL_RE = re.compile(
    rf"https://{HOST}(?::[0-9]{{1,5}})?(?:/[A-Za-z0-9][A-Za-z0-9._~-]{{0,99}}){{0,6}}/?"
)
#: an https origin only (S3 endpoint, ntfy server): host[:port]
ORIGIN_RE = re.compile(rf"https://{HOST}(?::[0-9]{{1,5}})?")
TOPIC_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
ACCESS_KEY_RE = re.compile(r"[A-Za-z0-9]{8,128}")
SECRET_KEY_RE = re.compile(r"[A-Za-z0-9/+][A-Za-z0-9/+=_.-]{7,255}")

JOURNAL_UNITS = (
    "pyexchangeserver",
    "litestream",
    "pyx-monitor",
    "pyx-config-backup",
    "pyx-restore-drill",
    "pyx-dmarc-digest",
    "pyx-admin-helper",
)
JOURNAL_LEVELS = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")
JOURNAL_MAX_LINES = 500


_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp")


def is_public_host(url: str) -> bool:
    """Whether the host of an ``https://host[:port]/...`` URL can be a public name. Refused: a
    loopback, private, link-local or other internal address in any spelling the resolver accepts
    (the last label of a name is never all digits or ``0x...``), ``localhost``, a name with one
    label and the suffixes that mean "this network" (P-3)."""
    host = url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0].lower().rstrip(".")
    labels = host.split(".")
    if len(labels) < 2 or host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        return False
    last = labels[-1]
    if last.isdigit() or last.startswith("0x"):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


class BadRequest(Exception):  # noqa: N818
    """The request does not fit the verb's schema."""


@dataclass(frozen=True)
class Field:
    kind: str  # "enum" | "int" | "bool" | "str"
    required: bool = False
    default: Any = None
    choices: tuple[str, ...] = ()
    lo: int = 0
    hi: int = 0
    pattern: re.Pattern[str] | None = None
    max_len: int = 300
    #: the string is a URL whose host must be a public name (an outbound call of this root process)
    public_host: bool = False

    def check(self, name: str, value: Any) -> Any:
        if self.kind == "enum":
            if not isinstance(value, str) or value not in self.choices:
                raise BadRequest(f"{name}: not one of the allowed values")
        elif self.kind == "int":
            if type(value) is not int or not self.lo <= value <= self.hi:
                raise BadRequest(f"{name}: not an integer from {self.lo} to {self.hi}")
        elif self.kind == "bool":
            if type(value) is not bool:
                raise BadRequest(f"{name}: not true or false")
        elif self.kind == "str":
            if (
                not isinstance(value, str)
                or len(value) > self.max_len
                or self.pattern is None
                or self.pattern.fullmatch(value) is None
            ):
                raise BadRequest(f"{name}: not in the expected form")
            if self.public_host and value and not is_public_host(value):
                raise BadRequest(f"{name}: must name a public host, not this machine or network")
        else:  # pragma: no cover - a table error
            raise BadRequest(f"{name}: unknown field kind")
        return value


def validate(schema: dict[str, Field], args: Any) -> dict[str, Any]:
    """Return the checked arguments with defaults filled in; refuse anything not in the schema."""
    if not isinstance(args, dict):
        raise BadRequest("args must be an object")
    extra = sorted(str(k) for k in args if k not in schema)
    if extra:
        raise BadRequest("unknown field: " + ", ".join(_clean(e, 30) for e in extra[:3]))
    out: dict[str, Any] = {}
    for name, spec in schema.items():
        if name in args:
            out[name] = spec.check(name, args[name])
        elif spec.required:
            raise BadRequest(f"{name}: missing")
        else:
            out[name] = spec.default
    return out


def _clean(text: str, limit: int = 200) -> str:
    """Printable ASCII only, clipped: anything that reaches a log line or a reply."""
    return "".join(c if " " <= c < "\x7f" else "?" for c in str(text))[:limit]


# --------------------------------------------------------------------------- #
# plumbing: subprocess, files, secrets
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Ran:
    rc: int
    out: str
    #: True when the binary does not exist
    missing: bool = False
    timed_out: bool = False


def run(argv: list[str], timeout: float, *, cwd: str | None = None, limit: int = 4000) -> Ran:
    """Run ``argv`` (always a list, never a shell). Output is capped; a missing binary or a timeout
    is a result, not an exception."""
    try:
        proc = subprocess.run(  # noqa: S603 - a list, no shell, fixed binaries
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            cwd=cwd,
            check=False,
        )
    except FileNotFoundError:
        return Ran(127, f"{argv[0]}: not found", missing=True)
    except subprocess.TimeoutExpired:
        return Ran(124, f"{Path(argv[0]).name}: timed out after {timeout:g}s", timed_out=True)
    except OSError as exc:
        return Ran(126, f"{Path(argv[0]).name}: {type(exc).__name__}", missing=True)
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    return Ran(proc.returncode, text[-limit:])


def has_binary(path: str) -> bool:
    """Whether ``path`` (absolute) is an executable file. ``PATH`` is never searched."""
    return os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    """Write through a temp file in the same directory, created 0600, renamed into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


SECRET_NAME = re.compile(r"SECRET|PASSWORD|TOKEN|KEY|URL", re.I)


def secret_values(cfg: Config) -> list[str]:
    """Every value that must never reach a reply: the backup and alert settings, the SSE-C key, the
    rspamd controller password, and secret-looking values of the server's env file (and, for a URL,
    its last path segment: the ntfy topic is the secret)."""
    found: set[str] = set()
    for path in (cfg.s3_env, cfg.ntfy_env):
        for value in read_env_file(path).values():
            found.add(value)
            if value.startswith(("http://", "https://")):
                found.add(value.rstrip("/").rsplit("/", 1)[-1])
    for path in (cfg.ssec_key, cfg.rspamd_password_file):
        with contextlib.suppress(OSError):
            found.add(path.read_text(encoding="utf-8").strip())
    for key, value in read_env_file(cfg.env_file).items():
        if SECRET_NAME.search(key) and not key.endswith(("_URL", "_PATH")):
            found.add(value)
    return sorted((v for v in found if len(v) >= 6), key=len, reverse=True)


def scrub(text: str, values: list[str]) -> str:
    for v in values:
        text = text.replace(v, "***")
    return text


# --------------------------------------------------------------------------- #
# replies
# --------------------------------------------------------------------------- #


class Refused(Exception):  # noqa: N818
    """A verb that cannot proceed: becomes ``{"ok": false, "error": code}``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


Reply = dict[str, Any]


def ok(message: str = "", **data: Any) -> Reply:
    return {"ok": True, "error": None, "message": message, "data": data}


def fail(code: str, message: str, **data: Any) -> Reply:
    return {"ok": False, "error": code, "message": message, "data": data}


# --------------------------------------------------------------------------- #
# the safe restart (spec 2.4) and its state file
# --------------------------------------------------------------------------- #

_restart_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# settings-revert, done here with the standard library
# --------------------------------------------------------------------------- #
#
# The helper used to run the checkout's ``pyexchange-admin settings-revert``: code from a tree the
# server can write, run as root. It now does the same thing itself, on the database named in its own
# configuration. The key lists below copy ``adminops.settings`` (a test pins that they agree).

REVERT_KEY = "settings_revert"
#: ``settings.KNOWN`` less ``settings.HOT_KEYS``: the stored settings a restart can change.
REVERTABLE_SETTINGS = frozenset(
    {
        "SMARTHOST",
        "SMARTHOST_USER",
        "SMARTHOST_PASSWORD",
        "SMTP_LIMITS",
        "SMTP_MAX_CONNECTIONS",
        "SMTP_CONNECTIONS_PER_MINUTE",
        "SMTP_MESSAGES_PER_CONNECTION",
        "SMTP_RECIPIENTS_PER_MESSAGE",
        "SMTP_MESSAGES_PER_HOUR",
        "SMTP_AUTH_MESSAGES_PER_HOUR",
        "SMTP_AUTH_RECIPIENTS_PER_MESSAGE",
        "SMTP_LIMIT_EXEMPT",
        "AUTH_LIMIT",
        "AUTH_LIMIT_THRESHOLD",
        "AUTH_LIMIT_WINDOW",
        "AUTH_LIMIT_BLOCKS",
        "GREYLIST",
        "GREYLIST_MIN_WAIT",
        "HELO_FORGERY_REJECT",
        "INBOUND_AUTH",
        "LOG_LEVEL",
        "DMARC_REPORT_ADDRESS",
        "RSPAMD_URL",
        "RSPAMD_PASSWORD",
    }
)
SECRET_SETTINGS = frozenset({"SMARTHOST_PASSWORD", "RSPAMD_PASSWORD"})
_DB_URL_RE = re.compile(r"^sqlite(?:\+pysqlite)?:///(?P<path>[^?#]+)$")


def database_path(cfg: Config) -> Path | None:
    """The server's SQLite file: ``cfg.database``, else ``PYEXCHANGE_DATABASE_URL`` in the env
    file (a relative path starts at ``cfg.app_dir``; no URL: ``cfg.data_dir``).
    ``None`` for anything but a SQLite file."""
    if cfg.database is not None:
        return cfg.database
    url = read_env_file(cfg.env_file).get("PYEXCHANGE_DATABASE_URL", "")
    if not url:
        return cfg.data_dir / "pyexchange.db"
    match = _DB_URL_RE.match(url)
    if match is None:
        return None
    path = Path(match.group("path"))
    return path if path.is_absolute() else cfg.app_dir / path


def _audit_stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")


def audit_row_hash(prev: str, at: datetime, row: tuple[Any, ...]) -> str:
    """``adminops.audit.row_hash``: the previous hash and the row's fields, in a fixed encoding.
    ``row`` is ``(actor_id, actor, ip, action, target, detail)``."""
    body = json.dumps([prev, _audit_stamp(at), *row], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def revert_settings(cfg: Config) -> tuple[bool, str]:
    """Put the settings back as the snapshot row keeps them (``adminops.settings.revert``), and add
    the audit row, in one transaction. ``(True, text)`` also when there is no snapshot."""
    path = database_path(cfg)
    if path is None:
        return False, "the database is not a SQLite file"
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False, "the database path is not a regular file"
    except OSError:
        return False, "the database file is not there"
    try:
        con = sqlite3.connect(f"file:{quote(str(path))}?mode=rw", uri=True, timeout=15)
    except sqlite3.Error as exc:
        return False, f"cannot open the database: {type(exc).__name__}"
    try:
        con.isolation_level = None
        con.execute("BEGIN IMMEDIATE")
        try:
            anchors: list[tuple[int, str]] = []
            done = _revert_in(con, anchors)
            con.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                con.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        return False, f"the revert failed: {type(exc).__name__}"
    finally:
        con.close()
    for row_id, row_hash in anchors:  # after the commit, best effort, as the server's are
        append_anchor(cfg, row_id, row_hash)
    return True, "settings restored" if done else "no earlier settings were kept; nothing changed"


def _revert_in(con: sqlite3.Connection, anchor: list[tuple[int, str]]) -> bool:
    snap = con.execute("SELECT value FROM server_setting WHERE key = ?", (REVERT_KEY,)).fetchone()
    if snap is None:
        return False
    try:
        raw = json.loads(snap[0])
        old = {str(k): str(v) for k, v in raw.items() if k in REVERTABLE_SETTINGS}
    except (ValueError, AttributeError):
        old = {}
    now = datetime.now(UTC)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S.%f")
    for (key,) in con.execute("SELECT key FROM server_setting").fetchall():
        if key in REVERTABLE_SETTINGS and key not in old:
            con.execute("DELETE FROM server_setting WHERE key = ?", (key,))
    for key, value in old.items():
        con.execute(
            "INSERT INTO server_setting (key, value, is_secret, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?, 'helper') ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "is_secret = excluded.is_secret, updated_at = excluded.updated_at, "
            "updated_by = excluded.updated_by",
            (key, value, int(key in SECRET_SETTINGS), stamp),
        )
    con.execute("DELETE FROM server_setting WHERE key = ?", (REVERT_KEY,))
    detail = json.dumps({"settings": sorted(old)}, sort_keys=True, ensure_ascii=True)
    prev_row = con.execute("SELECT hash FROM admin_audit ORDER BY id DESC LIMIT 1").fetchone()
    prev = prev_row[0] if prev_row and prev_row[0] else ""
    fields = (None, "helper", "", "settings-revert", "", detail)
    row_hash = audit_row_hash(prev, now, fields)
    cur = con.execute(
        "INSERT INTO admin_audit "
        "(at, actor_id, actor, ip, action, target, detail, prev_hash, hash) "
        "VALUES (?, NULL, 'helper', '', 'settings-revert', '', ?, ?, ?)",
        (stamp, detail, prev, row_hash),
    )
    anchor.append((cur.lastrowid or 0, row_hash))
    return True


def _port_answers(cfg: Config) -> bool:
    try:
        with socket.create_connection((cfg.probe_host, cfg.probe_port), timeout=2.0):
            return True
    except OSError:
        return False


def _is_active(cfg: Config) -> bool:
    res = run([cfg.systemctl, "is-active", cfg.server_unit], 15)
    return res.rc == 0 and res.out.strip() == "active"


def _wait_until_up(cfg: Config) -> tuple[bool, float]:
    start = time.monotonic()
    while True:
        if _is_active(cfg) and _port_answers(cfg):
            return True, time.monotonic() - start
        if time.monotonic() - start >= cfg.restart_wait_s:
            return False, time.monotonic() - start
        time.sleep(cfg.poll_interval_s)


def _restart_and_wait(cfg: Config) -> dict[str, Any]:
    res = run([cfg.systemctl, "restart", cfg.server_unit], 90)
    attempt: dict[str, Any] = {"restart_rc": res.rc, "answered": False, "waited_s": 0.0}
    if res.rc != 0:
        attempt["restart_error"] = _clean(res.out, 300)
        return attempt
    up, waited = _wait_until_up(cfg)
    attempt["answered"] = up
    attempt["waited_s"] = round(waited, 1)
    return attempt


def _save_restart(cfg: Config, state: dict[str, Any]) -> None:
    atomic_write(cfg.restart_state, json.dumps(state, indent=2, sort_keys=True) + "\n")


def read_restart_state(cfg: Config) -> dict[str, Any] | None:
    """The last restart's record. A ``running`` record with no restart running in this process is
    a restart the helper did not live to finish: reported as ``interrupted``."""
    raw = read_json(cfg.restart_state)
    if not isinstance(raw, dict):
        return None
    if raw.get("state") == "running" and not _restart_lock.locked():
        raw = {**raw, "state": "interrupted", "message": "the helper stopped during the restart"}
    return raw


def verb_restart_server(cfg: Config, args: dict[str, Any]) -> Reply:
    if not _restart_lock.acquire(blocking=False):
        return fail("busy", "a restart is already running")
    try:
        state: dict[str, Any] = {
            "state": "running",
            "started_at": now_iso(),
            "finished_at": None,
            "attempts": [],
            "reverted": False,
            "revert_ok": None,
            "message": "restarting",
        }
        _save_restart(cfg, state)
        first = _restart_and_wait(cfg)
        state["attempts"].append(first)
        if first["answered"]:
            state.update(state="ok", message="the server restarted and answers")
        else:
            state["message"] = "no answer: reverting the settings"
            _save_restart(cfg, state)
            rev_ok, rev_text = revert_settings(cfg)
            state["reverted"] = True
            state["revert_ok"] = rev_ok
            state["revert_detail"] = _clean(scrub(rev_text, secret_values(cfg)), 300)
            _save_restart(cfg, state)
            second = _restart_and_wait(cfg)
            state["attempts"].append(second)
            if second["answered"]:
                state.update(
                    state="reverted",
                    message="the new settings did not start; the old ones are back and it answers"
                    if rev_ok
                    else "the server answers again, but the revert command failed",
                )
            else:
                state.update(
                    state="failed", message="the server does not answer, even after the revert"
                )
        state["finished_at"] = now_iso()
        _save_restart(cfg, state)
        return ok(state["message"], restart=state)
    finally:
        _restart_lock.release()


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #

CONTAINERS = ("rspamd", "rspamd-redis", "rspamd-unbound")
TIMERS = ("pyx-monitor.timer", "pyx-config-backup.timer", "pyx-restore-drill.timer")
SERVICES = ("pyexchangeserver", "litestream")


def verb_status(cfg: Config, args: dict[str, Any]) -> Reply:
    docker = has_binary(cfg.docker)
    containers: dict[str, str] = {}
    if docker:
        res = run([cfg.docker, "ps", "-a", "--format", "{{.Names}}\t{{.Status}}"], 10)
        if res.rc == 0:
            for line in res.out.splitlines():
                name, _, st = line.partition("\t")
                if name in CONTAINERS:
                    containers[name] = _clean(st, 60)
    services: dict[str, str] = {}
    for unit in (*SERVICES, "pyx-admin-helper.socket"):
        services[unit] = _clean(
            run([cfg.systemctl, "is-active", unit], 10).out.strip() or "unknown", 20
        )
    timers: dict[str, dict[str, str]] = {}
    for unit in TIMERS:
        timers[unit] = {
            "active": _clean(
                run([cfg.systemctl, "is-active", unit], 10).out.strip() or "unknown", 20
            ),
            "enabled": _clean(
                run([cfg.systemctl, "is-enabled", unit], 10).out.strip() or "unknown", 20
            ),
        }
    monitor: dict[str, Any] = {"last_run": None, "failing": []}
    raw = read_json(cfg.monitor_state_dir / "monitor_state.json")
    if isinstance(raw, dict):
        monitor["last_run"] = (
            raw.get("last_run") if isinstance(raw.get("last_run"), (int, float)) else None
        )
        checks = raw.get("checks")
        if isinstance(checks, dict):
            monitor["failing"] = sorted(
                _clean(k, 60) for k, v in checks.items() if isinstance(v, dict) and v.get("fails")
            )
    jobs: dict[str, Any] = {}
    for name in ("last_config_backup", "last_restore_drill", "last_dmarc_digest"):
        rec = read_json(cfg.monitor_state_dir / f"{name}.json")
        if isinstance(rec, dict):
            jobs[name] = {
                "ok": rec.get("ok") is True,
                "last_attempt": _clean(rec.get("last_attempt") or "", 30),
                "last_success": _clean(rec.get("last_success") or "", 30),
            }
    configured = {
        "s3": cfg.s3_env.is_file(),
        "ssec_key": cfg.ssec_key.is_file(),
        "ntfy": cfg.ntfy_env.is_file(),
        "rspamd_password": cfg.rspamd_password_file.is_file(),
        "litestream": litestream_installed(cfg),
    }
    return ok(
        "",
        docker=docker,
        containers=containers,
        services=services,
        timers=timers,
        monitor=monitor,
        jobs=jobs,
        configured=configured,
        restart=read_restart_state(cfg),
    )


# --------------------------------------------------------------------------- #
# rspamd, monitor, backup components
# --------------------------------------------------------------------------- #

RSPAMD_ABSENT_TEXT = "Docker is not installed on this box, so rspamd cannot be run here."


def verb_rspamd_enable(cfg: Config, args: dict[str, Any]) -> Reply:
    if not has_binary(cfg.docker):
        return ok(RSPAMD_ABSENT_TEXT, docker=False, enabled=False)
    res = run([cfg.bash, str(cfg.rspamd_script)], 600)
    if res.rc != 0:
        return fail(
            "failed",
            "the rspamd script failed: "
            + _clean(scrub(res.out, secret_values(cfg)).strip()[-300:], 300),
            docker=True,
        )
    try:
        password = cfg.rspamd_password_file.read_text(encoding="utf-8").strip()
    except OSError:
        return fail("failed", "rspamd started but its password file is missing", docker=True)
    return ok("rspamd is running", docker=True, enabled=True, password=password)


def verb_rspamd_disable(cfg: Config, args: dict[str, Any]) -> Reply:
    if not has_binary(cfg.docker):
        return ok(RSPAMD_ABSENT_TEXT, docker=False, disabled=False)
    res = run([cfg.docker, "stop", *CONTAINERS], 120)
    if res.rc != 0:
        return fail(
            "failed", "docker stop failed: " + _clean(res.out.strip()[-200:], 200), docker=True
        )
    return ok("rspamd is stopped", docker=True, disabled=True)


def _systemctl_units(cfg: Config, action: str, units: tuple[str, ...]) -> Reply:
    res = run([cfg.systemctl, action, "--now", *units], 60)
    if res.rc != 0:
        return fail("failed", f"systemctl {action} failed: " + _clean(res.out.strip()[-200:], 200))
    return ok(f"{action}d: " + ", ".join(units), units=list(units))


MONITOR_UNITS = ("pyx-monitor.timer",)
BACKUP_UNITS = ("litestream.service", "pyx-config-backup.timer", "pyx-restore-drill.timer")


def verb_monitor_enable(cfg: Config, args: dict[str, Any]) -> Reply:
    """Turn the monitor timer on. The monitor probes ``PYX_OPS_PUBLIC_HOST`` (the mail host) and,
    when ``PYX_OPS_WEBMAIL_HOST`` is set, the web sign-in page (``pyxops.common.Settings``); its
    defaults are the original box's names, so a new box passes its own here and they are kept in
    ``monitor.env``, which the monitor's unit reads."""
    pairs: dict[str, str] = {}
    if args["public_host"]:
        pairs["PYX_OPS_PUBLIC_HOST"] = args["public_host"]
    if args["webmail_host"]:
        pairs["PYX_OPS_WEBMAIL_HOST"] = args["webmail_host"]
    if pairs:
        merged = read_env_file(cfg.monitor_env)
        merged.update(pairs)
        atomic_write(cfg.monitor_env, _env_text(merged))
    return _systemctl_units(cfg, "enable", MONITOR_UNITS)


def verb_monitor_disable(cfg: Config, args: dict[str, Any]) -> Reply:
    return _systemctl_units(cfg, "disable", MONITOR_UNITS)


LITESTREAM_MISSING_TEXT = (
    "The Litestream program is not installed on this box, so backups cannot run yet. Download "
    "the 0.5.x release for your system from https://github.com/benbjohnson/litestream/releases, "
    "check its checksum, then run: sudo deployment/ops/install.sh --litestream-bin "
    "/path/to/litestream"
)


def litestream_installed(cfg: Config) -> bool:
    return cfg.litestream_bin.is_file() and os.access(cfg.litestream_bin, os.X_OK)


def verb_backup_enable(cfg: Config, args: dict[str, Any]) -> Reply:
    if not litestream_installed(cfg):
        return fail("litestream_missing", LITESTREAM_MISSING_TEXT)
    missing = [p.name for p in (cfg.s3_env, cfg.ssec_key) if not p.is_file()]
    if missing:
        return fail("not_configured", "backup is not configured yet: missing " + ", ".join(missing))
    return _systemctl_units(cfg, "enable", BACKUP_UNITS)


def verb_backup_disable(cfg: Config, args: dict[str, Any]) -> Reply:
    return _systemctl_units(cfg, "disable", BACKUP_UNITS)


def _nonempty(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _env_text(pairs: dict[str, str]) -> str:
    return "".join(f"{k}={v}\n" for k, v in pairs.items())


def verb_alerts_configure(cfg: Config, args: dict[str, Any]) -> Reply:
    if _nonempty(cfg.ntfy_env) and not args["overwrite"]:
        return fail("exists", "alerts are already configured; send overwrite=true to replace them")
    pairs = read_env_file(cfg.ntfy_env) if args["overwrite"] else {}
    pairs["PYX_NTFY_URL"] = f"{args['ntfy_server']}/{args['ntfy_topic']}"
    if args["healthcheck_url"]:
        pairs["PYX_HEALTHCHECK_URL"] = args["healthcheck_url"]
    atomic_write(cfg.ntfy_env, _env_text(pairs))
    return ok("alert settings written", written=True, healthcheck="PYX_HEALTHCHECK_URL" in pairs)


def _ntfy_post(cfg: Config, title: str, text: str, priority: str, what: str) -> Reply:
    url = read_env_file(cfg.ntfy_env).get("PYX_NTFY_URL", "")
    if not url:
        return fail("not_configured", "no ntfy URL is configured")
    request = urllib.request.Request(
        url,
        data=text.encode("ascii", "replace"),
        headers={"Title": title, "Priority": priority, "User-Agent": "pyx-ops"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=cfg.http_timeout_s) as resp:  # noqa: S310
            sent = 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return fail("failed", f"the {what} was not delivered ({type(exc).__name__})", sent=False)
    if not sent:
        return fail("failed", f"the ntfy server did not accept the {what}", sent=False)
    return ok(f"{what} sent", sent=True)


def verb_alerts_test(cfg: Config, args: dict[str, Any]) -> Reply:
    return _ntfy_post(
        cfg,
        "pyexchangeserver test alert",
        "Test alert from the admin panel. If you read this, alerts work.",
        "default",
        "test alert",
    )


def verb_alerts_send(cfg: Config, args: dict[str, Any]) -> Reply:
    """A short notice the server wants pushed (an admin granted, a new sign-in address ...). The
    text is printable ASCII by the schema and carries no mail content."""
    return _ntfy_post(cfg, args["title"], args["message"], args["priority"], "alert")


def verb_backup_configure(cfg: Config, args: dict[str, Any]) -> Reply:
    if _nonempty(cfg.s3_env) and not args["overwrite"]:
        return fail(
            "exists", "backup is already configured; send overwrite=true to replace the S3 settings"
        )
    pairs = {
        "LITESTREAM_ACCESS_KEY_ID": args["access_key_id"],
        "LITESTREAM_SECRET_ACCESS_KEY": args["secret_access_key"],
        "PYX_BACKUP_BUCKET": args["bucket"],
        "PYX_BACKUP_ENDPOINT": args["endpoint"],
    }
    generated = ""
    if not cfg.ssec_key.exists():
        generated = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
        atomic_write(cfg.ssec_key, generated + "\n")
    atomic_write(cfg.s3_env, _env_text(pairs))
    with contextlib.suppress(OSError):
        os.chmod(cfg.backup_dir, 0o700)
    if generated:
        return ok(
            "backup settings written; the encryption key is shown once, keep a copy off this box",
            written=True,
            ssec_key_generated=True,
            ssec_key=generated,
        )
    return ok(
        "backup settings written; the existing encryption key was kept",
        written=True,
        ssec_key_generated=False,
    )


# --------------------------------------------------------------------------- #
# journal
# --------------------------------------------------------------------------- #


def verb_journal(cfg: Config, args: dict[str, Any]) -> Reply:
    argv = [
        cfg.journalctl,
        "-u",
        f"{args['unit']}",
        "-p",
        args["level"],
        "-n",
        str(args["lines"]),
        "--no-pager",
        "-o",
        "short-iso",
    ]
    res = run(argv, 20, limit=1 << 20)
    if res.rc != 0:
        return fail("failed", "journalctl failed: " + _clean(res.out.strip()[-200:], 200))
    values = secret_values(cfg)
    lines = [_clean(scrub(line, values), 1000) for line in res.out.splitlines()[-args["lines"] :]]
    return ok("", unit=args["unit"], lines=lines)


# --------------------------------------------------------------------------- #
# audit anchors
# --------------------------------------------------------------------------- #
#
# The admin audit log is a hash chain in the server's own database. Whoever can write that database
# can cut the tail off, or rewrite old rows and recompute the chain. After every committed audit row
# the server sends its id and hash here; they are appended to a file only this process writes, in a
# directory the server cannot reach. ``audit.verify`` compares the database with them: a row that is
# gone or whose hash changed shows. What this does NOT do: it does not cover rows after the last
# anchor, and a server that is itself compromised can add false anchors (they show as mismatches).

HASH_RE = re.compile(r"[0-9a-f]{64}")
ANCHOR_MAX_BYTES = 4 << 20
ANCHOR_MAX_ID = 2**53
#: An anchor's id may exceed the last one by at most this much (real ids rise by one a row).
ANCHOR_MAX_JUMP = 100_000
ANCHOR_LIST_LIMIT = 500
_anchor_lock = threading.Lock()
_ANCHOR_LINE = re.compile(r"^([0-9]{1,16}) ([0-9a-f]{64}) [0-9TZ:.-]{1,40}$")


def _last_anchor_id(fd: int, size: int) -> int:
    """The id on the file's last line (0 for an empty file)."""
    if size == 0:
        return 0
    tail = os.pread(fd, min(size, 512), max(0, size - 512)).decode("ascii", "replace")
    last = tail.rstrip("\n").rsplit("\n", 1)[-1]
    match = _ANCHOR_LINE.match(last)
    return int(match.group(1)) if match else 0


def append_anchor(cfg: Config, row_id: int, row_hash: str) -> tuple[bool, str]:
    """Append one anchor: the id must exceed the last one's (by no more than ``ANCHOR_MAX_JUMP``),
    the hash is 64 lower-case hex digits, and the file stays under ``ANCHOR_MAX_BYTES``."""
    if not 1 <= row_id <= ANCHOR_MAX_ID or HASH_RE.fullmatch(row_hash) is None:
        return False, "not an id and a hash"
    path = cfg.anchor_file
    with _anchor_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(
                path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
            )
        except OSError as exc:
            return False, f"cannot open the anchor file ({exc.strerror})"
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return False, "the anchor file is not a regular file"
            if info.st_size >= ANCHOR_MAX_BYTES:
                return False, "the anchor file is full"
            last = _last_anchor_id(fd, info.st_size)
            if row_id <= last:
                return False, "the id is not above the last anchor's"
            if row_id - last > ANCHOR_MAX_JUMP:
                return False, "the id is too far above the last anchor's"
            line = f"{row_id} {row_hash} {now_iso()}\n".encode("ascii")
            if os.write(fd, line) != len(line):
                return False, "the anchor was not written whole"
            os.fsync(fd)
        finally:
            os.close(fd)
    return True, ""


def read_anchors(cfg: Config, limit: int = ANCHOR_LIST_LIMIT) -> list[tuple[int, str]]:
    """The anchors, oldest first; at most ``limit``: the first, the last and evenly spaced ones
    between (each anchor's hash covers every row before it, so thinning loses little)."""
    try:
        fd = os.open(cfg.anchor_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return []
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return []
        raw = b""
        while len(raw) <= ANCHOR_MAX_BYTES:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            raw += chunk
    finally:
        os.close(fd)
    found: list[tuple[int, str]] = []
    for line in raw.decode("ascii", "replace").splitlines():
        match = _ANCHOR_LINE.match(line)
        if match is not None:
            found.append((int(match.group(1)), match.group(2)))
    if len(found) <= limit:
        return found
    step = (len(found) - 1) / (limit - 1)
    keep = sorted({round(i * step) for i in range(limit)})
    return [found[i] for i in keep]


def verb_audit_anchor(cfg: Config, args: dict[str, Any]) -> Reply:
    done, why = append_anchor(cfg, args["id"], args["hash"])
    return ok("anchored") if done else fail("rejected", why)


def verb_audit_anchors(cfg: Config, args: dict[str, Any]) -> Reply:
    return ok("", anchors=[[i, h] for i, h in read_anchors(cfg)])


# --------------------------------------------------------------------------- #
# the verb table
# --------------------------------------------------------------------------- #

OVERWRITE = Field("bool", default=False)


@dataclass(frozen=True)
class Verb:
    schema: dict[str, Field]
    run: Callable[[Config, dict[str, Any]], Reply]


VERBS: dict[str, Verb] = {
    "status": Verb({}, verb_status),
    "restart-server": Verb({}, verb_restart_server),
    "rspamd-enable": Verb({}, verb_rspamd_enable),
    "rspamd-disable": Verb({}, verb_rspamd_disable),
    "monitor-enable": Verb(
        {
            "public_host": Field("str", default="", pattern=HOST_RE, max_len=253),
            "webmail_host": Field("str", default="", pattern=HOST_RE, max_len=253),
        },
        verb_monitor_enable,
    ),
    "monitor-disable": Verb({}, verb_monitor_disable),
    "alerts-configure": Verb(
        {
            "ntfy_server": Field(
                "str", required=True, pattern=ORIGIN_RE, max_len=260, public_host=True
            ),
            "ntfy_topic": Field("str", required=True, pattern=TOPIC_RE, max_len=64),
            "healthcheck_url": Field(
                "str", default="", pattern=URL_RE, max_len=400, public_host=True
            ),
            "overwrite": OVERWRITE,
        },
        verb_alerts_configure,
    ),
    "audit-anchor": Verb(
        {
            "id": Field("int", required=True, lo=1, hi=ANCHOR_MAX_ID),
            "hash": Field("str", required=True, pattern=HASH_RE, max_len=64),
        },
        verb_audit_anchor,
    ),
    "audit-anchors": Verb({}, verb_audit_anchors),
    "alerts-test": Verb({}, verb_alerts_test),
    "alerts-send": Verb(
        {
            "title": Field("str", required=True, pattern=PRINTABLE_RE, max_len=80),
            "message": Field("str", required=True, pattern=PRINTABLE_RE, max_len=300),
            "priority": Field("enum", default="default", choices=NTFY_PRIORITIES),
        },
        verb_alerts_send,
    ),
    "backup-configure": Verb(
        {
            "endpoint": Field("str", required=True, pattern=ORIGIN_RE, max_len=260),
            "bucket": Field("str", required=True, pattern=BUCKET_RE, max_len=63),
            "access_key_id": Field("str", required=True, pattern=ACCESS_KEY_RE, max_len=128),
            "secret_access_key": Field("str", required=True, pattern=SECRET_KEY_RE, max_len=256),
            "overwrite": OVERWRITE,
        },
        verb_backup_configure,
    ),
    "backup-enable": Verb({}, verb_backup_enable),
    "backup-disable": Verb({}, verb_backup_disable),
    "journal": Verb(
        {
            "unit": Field("enum", required=True, choices=JOURNAL_UNITS),
            "level": Field("enum", default="info", choices=JOURNAL_LEVELS),
            "lines": Field("int", default=100, lo=1, hi=JOURNAL_MAX_LINES),
        },
        verb_journal,
    ),
}


def handle_request(cfg: Config, raw: bytes) -> Reply:
    """Parse, validate and run one request. Never raises."""
    verb_name = "?"
    try:
        if len(raw) > MAX_REQUEST_BYTES:
            raise BadRequest("request too large")
        try:
            req = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise BadRequest("not valid JSON") from None
        if not isinstance(req, dict):
            raise BadRequest("the request must be a JSON object")
        extra = sorted(str(k) for k in req if k not in ("verb", "args"))
        if extra:
            raise BadRequest("unknown field: " + ", ".join(_clean(e, 30) for e in extra[:3]))
        name = req.get("verb")
        if not isinstance(name, str) or name not in VERBS:
            verb_name = _clean(name, 40) if isinstance(name, str) else "?"
            return fail("unknown_verb", "unknown verb")
        verb_name = name
        verb = VERBS[name]
        args = validate(verb.schema, req.get("args", {}))
        reply = verb.run(cfg, args)
    except BadRequest as exc:
        reply = fail("bad_request", str(exc))
    except Refused as exc:
        reply = fail(exc.code, exc.message)
    except Exception as exc:  # a bug in a verb must not kill the helper or leak details
        reply = fail("internal", f"internal error ({type(exc).__name__})")
    reply["verb"] = verb_name
    return reply


# --------------------------------------------------------------------------- #
# the server
# --------------------------------------------------------------------------- #


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def peer_uid(conn: socket.socket) -> int:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


def read_request(conn: socket.socket) -> bytes:
    """Read until a newline or EOF: at most MAX_REQUEST_BYTES + 1 bytes, READ_TIMEOUT_S in all."""
    deadline = time.monotonic() + READ_TIMEOUT_S
    buf = b""
    while len(buf) <= MAX_REQUEST_BYTES:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        conn.settimeout(left)
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
        if b"\n" in chunk:
            buf = buf.split(b"\n", 1)[0]
            break
    return buf[: MAX_REQUEST_BYTES + 1]


def serve_connection(cfg: Config, conn: socket.socket) -> None:
    started = time.monotonic()
    verb = "?"
    outcome = "error"
    uid = -1
    try:
        uid = peer_uid(conn)
        if uid not in cfg.allowed_uids:
            reply = fail("forbidden", "this account may not use the helper")
            outcome = "forbidden"
        else:
            try:
                raw = read_request(conn)
            except TimeoutError:
                reply = fail("bad_request", "the request was not received in time")
                outcome = "timeout"
            else:
                reply = handle_request(cfg, raw)
                outcome = "ok" if reply["ok"] else str(reply["error"])
        verb = str(reply.pop("verb", "?"))
        data = (json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8")
        conn.settimeout(10)
        with contextlib.suppress(OSError):  # the caller may be the very server being restarted
            conn.sendall(data)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            conn.close()
        log(
            f"pyx-admin-helper verb={_clean(verb, 40)} uid={uid} outcome={_clean(outcome, 30)} "
            f"ms={int((time.monotonic() - started) * 1000)}"
        )


def listen_socket(path: str) -> socket.socket:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o117)  # 0660
    try:
        sock.bind(path)
    finally:
        os.umask(old)
    sock.listen(16)
    return sock


def activated_socket() -> socket.socket:
    """The socket systemd passed (fd 3), after checking LISTEN_PID and LISTEN_FDS."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise SystemExit(
            "no socket from systemd: run through pyx-admin-helper.socket or use --socket PATH"
        )
    return socket.socket(fileno=3)


@dataclass
class Server:
    cfg: Config
    sock: socket.socket
    idle_timeout_s: float = 0.0
    stop: threading.Event = field(default_factory=threading.Event)
    _slots: threading.Semaphore = field(
        default_factory=lambda: threading.Semaphore(MAX_CONNECTIONS)
    )
    _active: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _run_one(self, conn: socket.socket) -> None:
        try:
            serve_connection(self.cfg, conn)
        finally:
            with self._lock:
                self._active -= 1
            self._slots.release()

    def serve_forever(self) -> None:
        self.sock.settimeout(0.5)
        last = time.monotonic()
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                with self._lock:
                    busy = self._active
                if (
                    self.idle_timeout_s
                    and not busy
                    and time.monotonic() - last > self.idle_timeout_s
                ):
                    return
                continue
            except OSError:
                return
            last = time.monotonic()
            if not self._slots.acquire(blocking=False):
                with contextlib.suppress(OSError):
                    conn.sendall(
                        b'{"ok":false,"error":"busy","message":"too many requests","data":{}}\n'
                    )
                    conn.close()
                continue
            with self._lock:
                self._active += 1
            threading.Thread(target=self._run_one, args=(conn,), daemon=True).start()
            last = time.monotonic()


#: The only places a command is looked up for what the helper starts (the scripts it runs call
#: ``docker``, ``install`` and the like by name). Never the checkout.
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def harden_environment(environ: dict[str, str] | os._Environ[str]) -> None:
    """A fixed ``PATH`` and nothing that makes a child load code from elsewhere."""
    environ["PATH"] = SAFE_PATH
    for name in list(environ):
        if name.startswith(("PYTHON", "LD_", "PERL", "RUBY")) or name in ("BASH_ENV", "ENV"):
            del environ[name]


def main(argv: list[str] | None = None) -> int:
    harden_environment(os.environ)
    parser = argparse.ArgumentParser(
        description="pyx-admin-helper (root helper of the admin panel)"
    )
    parser.add_argument(
        "--socket", metavar="PATH", help="listen on PATH instead of the systemd socket (tests)"
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=0.0,
        help="exit after this many idle seconds (0 = never)",
    )
    ns = parser.parse_args(argv)
    cfg = load_config()
    sock = listen_socket(ns.socket) if ns.socket else activated_socket()
    log(f"pyx-admin-helper started pid={os.getpid()} allowed_uids={list(cfg.allowed_uids)}")
    Server(cfg, sock, ns.idle_timeout).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
