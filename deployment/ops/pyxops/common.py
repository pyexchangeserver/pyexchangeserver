"""Shared plumbing: settings, env files, secrets redaction, ntfy, the dead-man ping, state files.

Rules every module here follows:

* No secret ever reaches a log line, an alert, an exception message or a state file. Secrets are the
  S3 keys, the SSE-C key, the ntfy URL (the topic is the only protection on a public ntfy server)
  and the health-check URL. :class:`Redactor` scrubs known values from any text before it is
  printed.
* Nothing here talks to the mail server's database except read-only (see :mod:`pyxops.checks`).
* Every path is a :class:`Settings` field with a ``PYX_OPS_<NAME>`` environment override, so the
  tests (and a dry run on a scratch box) redirect all of it without touching ``/etc``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: Default location of the root-only secrets (see docs/operations.md).
BACKUP_DIR = Path("/etc/pyexchangeserver/backup")


#: Read by ``lib.sh`` and (when it exists) by :meth:`Settings.from_env`; both see the same values.
OPS_ENV_FILE = Path("/etc/pyexchangeserver/ops.env")
#: The shell tooling's names for the settings they share with this package.
SHARED_NAMES = {
    "APP_DIR": "PYX_APP_DIR",
    "DATA_DIR": "PYX_STATE_DIR",
    "DATABASE_FILE": "PYX_DB_FILE",
    "DB_BACKUP_DIR": "PYX_BACKUP_DIR",
    "DEPLOY_STATE_DIR": "PYX_DEPLOY_STATE_DIR",
    "BUNDLE_EXTRA_FILES": "PYX_BUNDLE_EXTRA_FILES",
}


def _convert(annotation: Any, raw: str) -> Any:
    name = annotation if isinstance(annotation, str) else getattr(annotation, "__name__", "")
    if name == "int":
        return int(raw)
    if name == "Path":
        return Path(raw)
    return raw


@dataclass(frozen=True)
class Settings:
    """Where everything lives. Defaults are the systemd layout of docs/decisions.md PD-5
    (the code in
    ``/opt/pyexchangeserver``, the state in ``/var/lib/pyexchange``, the configuration in
    ``/etc/pyexchangeserver``, database copies in ``/var/backups/pyexchangeserver``); each is
    overridden by ``PYX_OPS_<FIELD>`` or by the same names ``lib.sh`` reads (``PYX_APP_DIR``,
    ``PYX_STATE_DIR``, ``PYX_DB_FILE``, ``PYX_BACKUP_DIR``, ``PYX_BUNDLE_EXTRA_FILES``), in the
    environment or in ``/etc/pyexchangeserver/ops.env``."""

    etc_dir: Path = Path("/etc/pyexchangeserver")
    backup_dir: Path = BACKUP_DIR
    app_dir: Path = Path("/opt/pyexchangeserver")
    #: the server's state: the database ``pyexchange.db`` (``lib.sh``: ``PYX_STATE_DIR``)
    data_dir: Path = Path("/var/lib/pyexchange")
    #: the database file when it is not ``<data_dir>/pyexchange.db`` (``PYX_DB_FILE``)
    database_file: Path = Path()
    #: where the pre-deploy database copies go (``PYX_BACKUP_DIR``)
    db_backup_dir: Path = Path("/var/backups/pyexchangeserver")
    #: extra files to put in the config bundle, separated by ``:`` (``PYX_BUNDLE_EXTRA_FILES``)
    bundle_extra_files: str = ""
    app_env_file: Path = Path("/etc/pyexchangeserver/pyexchange.env")
    systemd_dir: Path = Path("/etc/systemd/system")
    state_dir: Path = Path("/var/lib/pyx-monitor")
    deploy_state_dir: Path = Path("/var/lib/pyx-deploy")
    litestream_bin: str = "/usr/local/bin/litestream"
    litestream_config: Path = Path("/etc/pyexchangeserver/litestream.yml")
    litestream_socket: Path = Path("/run/litestream.sock")
    #: The server's public mail host name, which the monitor connects to. Empty: the server's own
    #: ``PYEXCHANGE_HELO_NAME`` (from ``app_env_file``) when that file names one.
    public_host: str = ""
    #: the web UI's public name (``webmail.example.org``); empty = the web UI is not live and its
    #: sign-in page is not checked. Set ``PYX_OPS_WEBMAIL_HOST`` in the monitor's unit at go-live
    #: (docs/operations.md).
    webmail_host: str = ""
    #: Bucket key prefix of everything this tooling writes: ``<prefix>/db`` (Litestream) and
    #: ``<prefix>/config/`` (the nightly bundle). The integration test points it at ``_ops1-test``.
    s3_prefix: str = "pyexchange"
    docker_bin: str = "docker"
    redis_container: str = "rspamd-redis"
    #: name of the Docker container of a reverse proxy in front of the server; empty = none, and
    #: no container check for it (``PYX_OPS_FRONT_DOOR_CONTAINER``)
    front_door_container: str = ""
    systemctl_bin: str = "systemctl"
    journalctl_bin: str = "journalctl"
    #: ``systemd`` (a host install) or ``docker`` (the ``monitor`` compose profile, one container,
    #: ``PYX_OPS_DEPLOYMENT=docker``): the docker defaults are in :func:`docker_defaults`.
    deployment: str = "systemd"
    #: the address families of the public checks, ``v4 v6`` or ``v4`` (``PYX_OPS_IP_FAMILIES``;
    #: Docker's default is ``v4``: see ``checks.ip_families``)
    ip_families: str = "v4 v6"
    #: docker mode: the server's name on the compose network and its SMTP port there
    server_host: str = "pyexchange"
    server_smtp_port: int = 2525
    #: docker mode: ``PYEXCHANGE_RSPAMD_URL`` (empty = rspamd is not used, no check for it)
    rspamd_url: str = ""
    #: docker mode: where rspamd's Redis answers (``PING``)
    redis_port: int = 6379
    #: ports the monitor probes on the public name (the tests point them at local fakes)
    https_port: int = 443
    smtp_port: int = 25
    submission_port: int = 587
    #: extra CA bundle for the monitor's TLS checks (tests only; empty = the system trust store)
    tls_ca_file: str = ""
    disk_path: str = "/"
    #: where the weekly restore drill makes its scratch copies (deleted when it ends)
    drill_tmp: Path = Path("/var/tmp")

    @property
    def database(self) -> Path:
        return (
            self.database_file if self.database_file != Path() else self.data_dir / "pyexchange.db"
        )

    @property
    def extra_files(self) -> list[Path]:
        return [Path(p) for p in self.bundle_extra_files.split(":") if p.strip()]

    @property
    def docker(self) -> bool:
        return self.deployment == "docker"

    @property
    def s3_env_file(self) -> Path:
        return self.backup_dir / ("litestream.env" if self.docker else "s3.env")

    @property
    def ntfy_env_file(self) -> Path:
        return self.backup_dir / ("monitor.env" if self.docker else "ntfy.env")

    @property
    def logs_hint(self) -> str:
        """How an operator reads the server's log."""
        return "docker compose logs pyexchange" if self.docker else "journalctl -u pyexchangeserver"

    @property
    def ssec_key_file(self) -> Path:
        return self.backup_dir / "ssec.key"

    @property
    def config_prefix(self) -> str:
        return f"{self.s3_prefix.strip('/')}/config/"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        use_file = environ is None or "PYX_OPS_ENV" in environ
        environ = os.environ if environ is None else environ
        if use_file:
            ops_env = Path(environ.get("PYX_OPS_ENV") or OPS_ENV_FILE)
            environ = {**read_env_file(ops_env), **environ}
        values: dict[str, Any] = {}
        if environ.get("PYX_OPS_DEPLOYMENT") == "docker":
            values.update(docker_defaults(environ))
        for f in dataclasses.fields(cls):
            name = f.name.upper()
            raw = environ.get(f"PYX_OPS_{name}") or environ.get(SHARED_NAMES.get(name, ""))
            if raw:
                values[f.name] = _convert(f.type, raw)
        settings = cls(**values)
        if not settings.public_host and use_file and not settings.docker:
            helo = read_env_file(settings.app_env_file).get("PYEXCHANGE_HELO_NAME", "")
            settings = dataclasses.replace(settings, public_host=helo.strip())
        if not settings.public_host and use_file and not settings.docker:
            settings = dataclasses.replace(settings, public_host=_stored_helo_name(settings))
        return settings


def _stored_helo_name(settings: Settings) -> str:
    """The mail host the setup wizard keeps in the database (``HELO_NAME`` of ``server_setting``):
    a box set up by install-server.sh has it nowhere else. Read-only; "" when it cannot be read."""
    db = app_db_path(settings)
    if db is None or not db.is_file():
        return ""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("SELECT value FROM server_setting WHERE key = 'HELO_NAME'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    return str(row[0]).strip() if row and row[0] else ""


def docker_defaults(environ: Mapping[str, str]) -> dict[str, Any]:
    """The settings of the ``monitor`` container (compose.yaml): the paths of the image and of the
    one volume, the secrets mounted at ``/run/secrets``, and the names the server itself is
    configured with, read from the container's environment (the same ``pyexchange.env`` and image
    environment as the server's). Any ``PYX_OPS_<FIELD>`` still overrides one."""
    port = environ.get("PYEXCHANGE_SMTP_PORT", "").strip()
    return {
        "deployment": "docker",
        "ip_families": "v4",
        "backup_dir": Path("/run/secrets"),
        "app_dir": Path("/app"),
        "data_dir": Path("/data"),
        "state_dir": Path("/data/monitor"),
        "drill_tmp": Path("/data/.drill-tmp"),
        "litestream_bin": "/usr/local/bin/litestream",
        "litestream_config": Path("/etc/litestream.yml"),
        "litestream_socket": Path("/data/.litestream.sock"),
        "disk_path": "/data",
        "public_host": environ.get("PYEXCHANGE_HELO_NAME", "").strip(),
        "webmail_host": environ.get("PYEXCHANGE_DIRECT_WEB_HOST", "").strip(),
        "rspamd_url": environ.get("PYEXCHANGE_RSPAMD_URL", "").strip().rstrip("/"),
        "server_smtp_port": int(port) if port.isdigit() else 2525,
    }


def app_env(settings: Settings) -> dict[str, str]:
    """The server's ``PYEXCHANGE_*`` settings: its env file on a host install, the container's own
    environment in docker mode (where there is no such file)."""
    if settings.docker:
        return {k: v for k, v in os.environ.items() if k.startswith("PYEXCHANGE_")}
    return read_env_file(settings.app_env_file)


# --------------------------------------------------------------------------- #
# env files and secrets
# --------------------------------------------------------------------------- #


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a systemd-style ``KEY=VALUE`` file (comments, ``export``, matching quotes). Missing
    file -> empty dict (callers report the missing value, never the path's contents)."""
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


@dataclass(frozen=True)
class Secrets:
    """Everything secret the tooling reads. ``repr`` is deliberately empty of values."""

    access_key_id: str = field(default="", repr=False)
    secret_access_key: str = field(default="", repr=False)
    bucket: str = ""
    endpoint: str = ""
    ntfy_url: str = field(default="", repr=False)
    healthcheck_url: str = field(default="", repr=False)
    ssec_key_b64: str = field(default="", repr=False)
    #: the bucket's region when the Litestream config names ``${PYX_BACKUP_REGION}`` (docker)
    region: str = ""

    @property
    def backup_configured(self) -> bool:
        """The S3 settings Litestream and the drill need are all present."""
        return all((self.access_key_id, self.secret_access_key, self.bucket, self.endpoint))

    def values(self) -> list[str]:
        """The strings that must never be printed (anything shorter than 6 chars is not secret)."""
        cand = [
            self.access_key_id,
            self.secret_access_key,
            self.ntfy_url,
            self.healthcheck_url,
            self.ssec_key_b64,
        ]
        # the topic alone (last path segment of the ntfy URL) is the actual secret
        if self.ntfy_url:
            cand.append(self.ntfy_url.rstrip("/").rsplit("/", 1)[-1])
        if self.healthcheck_url:
            cand.append(self.healthcheck_url.rstrip("/").rsplit("/", 1)[-1])
        return [c for c in cand if len(c) >= 6]

    def litestream_env(
        self, base: Mapping[str, str] | None = None, *, database: Path | None = None
    ) -> dict[str, str]:
        """The environment the ``litestream`` binary expands its config from (bucket, endpoint,
        credentials, and ``PYX_DB_FILE``, the database ``litestream.yml`` names: the
        ``pyx-litestream`` wrapper exports it, a direct call must be given ``database``)."""
        env = dict(os.environ if base is None else base)
        env.update(
            LITESTREAM_ACCESS_KEY_ID=self.access_key_id,
            LITESTREAM_SECRET_ACCESS_KEY=self.secret_access_key,
            PYX_BACKUP_BUCKET=self.bucket,
            PYX_BACKUP_ENDPOINT=self.endpoint,
        )
        if self.region:
            env["PYX_BACKUP_REGION"] = self.region
        if database is not None:
            env["PYX_DB_FILE"] = str(database)
        return env


def load_secrets(settings: Settings) -> Secrets:
    s3 = read_env_file(settings.s3_env_file)
    ntfy = read_env_file(settings.ntfy_env_file)
    key = ""
    with contextlib.suppress(OSError):
        key = settings.ssec_key_file.read_text(encoding="utf-8").strip()
    return Secrets(
        access_key_id=s3.get("LITESTREAM_ACCESS_KEY_ID", ""),
        secret_access_key=s3.get("LITESTREAM_SECRET_ACCESS_KEY", ""),
        bucket=s3.get("PYX_BACKUP_BUCKET", ""),
        endpoint=s3.get("PYX_BACKUP_ENDPOINT", ""),
        region=s3.get("PYX_BACKUP_REGION", ""),
        ntfy_url=ntfy.get("PYX_NTFY_URL", ""),
        healthcheck_url=ntfy.get("PYX_HEALTHCHECK_URL", ""),
        ssec_key_b64=key,
    )


class Redactor:
    """Replaces every known secret value in a string with ``***``."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        # longest first, so a URL is replaced before the topic inside it
        self._values = sorted({s for s in secrets if s}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for v in self._values:
            text = text.replace(v, "***")
        return text


def log(message: str, *, redact: Redactor | None = None, stream: Any = None) -> None:
    """One timestamped line to stdout (journald picks it up)."""
    if redact is not None:
        message = redact(message)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {message}", file=stream or sys.stdout, flush=True)


# --------------------------------------------------------------------------- #
# ntfy and the dead-man ping
# --------------------------------------------------------------------------- #


def _ascii_header(text: str) -> str:
    return " ".join(text.split()).encode("ascii", "replace").decode("ascii")[:200]


def send_ntfy(
    url: str,
    title: str,
    message: str,
    *,
    priority: str = "default",
    tags: str = "",
    timeout: float = 15.0,
    redact: Redactor | None = None,
) -> bool:
    """POST one notification. Returns True on 2xx. Never raises, never prints the URL.

    The message must already be free of secrets and mail content; it is also passed through
    ``redact`` as a last line of defence."""
    if not url:
        return False
    body = (redact(message) if redact else message)[:3500]
    headers = {"Title": _ascii_header(title), "Priority": priority, "User-Agent": "pyx-ops"}
    if tags:
        headers["Tags"] = tags
    request = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log(f"ntfy delivery failed: {type(exc).__name__}", redact=redact)
        return False


def ping_healthcheck(url: str, *, timeout: float = 15.0, redact: Redactor | None = None) -> bool:
    """GET the dead-man URL (Healthchecks.io style). Empty URL -> nothing to do (returns False)."""
    if not url:
        return False
    request = urllib.request.Request(url, headers={"User-Agent": "pyx-ops"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log(f"health-check ping failed: {type(exc).__name__}", redact=redact)
        return False


# --------------------------------------------------------------------------- #
# state files
# --------------------------------------------------------------------------- #


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def atomic_write_json(path: Path, data: Any, *, mode: int = 0o600) -> None:
    """Write ``data`` as JSON through a temp file + rename in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(ts: datetime | float) -> str:
    if not isinstance(ts, datetime):
        ts = datetime.fromtimestamp(ts, UTC)
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def record_job(
    settings: Settings, name: str, *, ok: bool, detail: str, now: float | None = None
) -> None:
    """Remember the outcome of a timer job in ``<state_dir>/<name>.json``: the monitor reads
    ``last_success`` for staleness, so a failed run never refreshes it."""
    path = settings.state_dir / f"{name}.json"
    prev = read_json(path)
    prev = prev if isinstance(prev, dict) else {}
    stamp = iso(time.time() if now is None else now)
    record = {
        "last_attempt": stamp,
        "ok": ok,
        "detail": detail[:500],
        "last_success": stamp if ok else prev.get("last_success"),
    }
    atomic_write_json(path, record)


# --------------------------------------------------------------------------- #
# subprocess helper
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run(
    cmd: list[str],
    *,
    timeout: float = 60.0,
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
) -> Completed:
    """Run a command, never raising: a missing binary / a timeout is a non-zero result (127/124)."""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=None if env is None else dict(env),
            cwd=cwd,
            check=False,
        )
    except FileNotFoundError:
        return Completed(127, "", f"command not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        return Completed(124, "", f"timed out after {timeout:g}s: {cmd[0]}")
    except OSError as exc:
        return Completed(126, "", f"cannot run {cmd[0]}: {type(exc).__name__}")
    return Completed(proc.returncode, proc.stdout, proc.stderr)


def db_path_from_url(url: str, app_dir: Path) -> Path | None:
    """The file behind a SQLAlchemy sqlite URL (``sqlite:////abs`` absolute, ``sqlite:///rel``
    relative to ``app_dir``, the server's working directory); None for memory / non-sqlite."""
    if not url.startswith("sqlite"):
        return None
    _, sep, rest = url.partition(":///")
    if not sep or not rest or rest == ":memory:":
        return None
    path = Path(rest)
    return path if path.is_absolute() else app_dir / path


def named_db_path(settings: Settings) -> Path | None:
    """The database file ``PYEXCHANGE_DATABASE_URL`` in the server's env file names; None when it
    names none (callers that must never guess, like the rehearsal, use this)."""
    return db_path_from_url(app_env(settings).get("PYEXCHANGE_DATABASE_URL", ""), settings.app_dir)


def app_db_path(settings: Settings) -> Path | None:
    """The live database file: the one the env file names, else the setting
    (``<data_dir>/pyexchange.db``, ``PYX_DB_FILE``)."""
    if not app_env(settings).get("PYEXCHANGE_DATABASE_URL"):
        return settings.database
    return named_db_path(settings)
