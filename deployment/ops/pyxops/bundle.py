"""The nightly config/secrets bundle: what goes in, how it is built, how it is checked.

A bundle is a ``.tar.gz`` whose members mirror the filesystem (``etc/pyexchangeserver/...`` so that
``tar -xzf bundle.tar.gz -C /`` puts everything back), plus ``MANIFEST.json`` (every file with size,
mode and sha256) and, if cheap, ``extra/rspamd-redis-dump.rdb``.

**The SSE-C key itself is never in a bundle** -- a backup that contains its own key is useless the
day the box is lost. :func:`select_files` skips any file named ``ssec.key``; :func:`build_bundle`
re-checks the finished archive; :func:`verify_bundle` (used after the build and by the weekly
drill) fails if it ever finds one.
"""

from __future__ import annotations

import grp
import hashlib
import io
import json
import os
import pwd
import socket
import stat
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .common import Settings, iso, utc_now

#: Logical (restore-to) locations -- the real paths are the production ones; tests relocate the
#: sources through Settings but the archive layout stays the same.
ARC_ETC = "etc/pyexchangeserver"
ARC_SYSTEMD = "etc/systemd/system"
ARC_EXTRA = "extra/files"
ARC_REDIS = "extra/rspamd-redis-dump.rdb"
MANIFEST = "MANIFEST.json"

#: File names that must never be archived, wherever they are found: the key itself and anything
#: that looks like a copy of it (``ssec.key.old``, ``ssec.key~``, ``ssec.bak`` ...).
NEVER_ARCHIVE_PREFIX = "ssec"


def is_key_file(name: str) -> bool:
    return name.lower().startswith(NEVER_ARCHIVE_PREFIX)


#: systemd units this tooling and the server own (the pyx-* ones and litestream are installed by
#: install.sh; drop-ins of the server unit are included too).
UNIT_NAMES = ("pyexchangeserver.service", "litestream.service")
UNIT_GLOBS = ("pyx-*.service", "pyx-*.timer", "pyx-*.socket", "pyexchangeserver.service.d/*.conf")

MAX_FILE_BYTES = 16 * 1024 * 1024

#: A bundle without these is not a usable restore point.
REQUIRED_MEMBERS = (
    f"{ARC_ETC}/pyexchange.env",
    f"{ARC_ETC}/backup/s3.env",
    f"{ARC_SYSTEMD}/pyexchangeserver.service",
)
#: ... and at least one DKIM key under this directory (outbound mail cannot be signed without it).
REQUIRED_DIRS = (f"{ARC_ETC}/dkim/",)


class BundleError(RuntimeError):
    pass


@dataclass(frozen=True)
class Member:
    arcname: str
    path: Path


def _is_regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def select_files(settings: Settings) -> list[Member]:
    """Everything that belongs in the bundle, sorted by archive name. Pure filesystem reads."""
    ssec = settings.ssec_key_file
    members: dict[str, Path] = {}

    def add(arc: str, path: Path) -> None:
        if is_key_file(path.name) or path == ssec:
            return
        if _is_regular(path):
            members[arc] = path

    if settings.etc_dir.is_dir():
        for path in sorted(settings.etc_dir.rglob("*")):
            rel = path.relative_to(settings.etc_dir).as_posix()
            add(f"{ARC_ETC}/{rel}", path)
    for name in UNIT_NAMES:
        add(f"{ARC_SYSTEMD}/{name}", settings.systemd_dir / name)
    for pattern in UNIT_GLOBS:
        for path in sorted(settings.systemd_dir.glob(pattern)):
            add(f"{ARC_SYSTEMD}/{path.relative_to(settings.systemd_dir).as_posix()}", path)
    for path in settings.extra_files:
        add(f"{ARC_EXTRA}/{path.as_posix().lstrip('/')}", path)
    return [Member(arc, members[arc]) for arc in sorted(members)]


@dataclass(frozen=True)
class BuildResult:
    path: Path
    sha256: str
    size: int
    files: int
    redis: str  # "included" | "stale" | "not included: <reason>"


RedisFetcher = Callable[[], tuple[bytes | None, str]]


def build_bundle(
    settings: Settings,
    dest: Path,
    fetch_redis: RedisFetcher | None = None,
    forbidden: tuple[str, ...] = (),
) -> BuildResult:
    """Write the bundle to ``dest`` (mode 0600) and return its description.

    ``forbidden`` are secret strings (the SSE-C key) that must not appear in any archived file: a
    stray copy of the key pasted into a note under ``/etc/pyexchangeserver`` fails the build."""
    members = select_files(settings)
    if not members:
        raise BundleError("nothing to back up: no files found")
    entries: list[tuple[str, bytes, int, int, int]] = []
    for m in members:
        data, file_mode, uid, gid = _read_regular(m)
        if len(data) > MAX_FILE_BYTES:
            raise BundleError(f"{m.arcname} is {len(data)} bytes (limit {MAX_FILE_BYTES})")
        for secret in forbidden:
            if secret and secret.encode() in data:
                raise BundleError(
                    f"{m.arcname} contains the backup encryption key; remove that copy"
                )
        entries.append((m.arcname, data, file_mode, uid, gid))
    redis_note = "not included: no fetcher"
    if fetch_redis is not None:
        blob, redis_note = fetch_redis()
        if blob is not None:
            entries.append((ARC_REDIS, blob, 0o600, 0, 0))
    manifest = {
        "created": iso(utc_now()),
        "host": socket.gethostname(),
        "files": [
            {
                "path": arc,
                "size": len(data),
                "mode": oct(mode),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            for arc, data, mode, _uid, _gid in entries
        ],
        "redis": redis_note,
        "restore": "tar -xzf <bundle> -C /   (then see docs/operations.md)",
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".bundle.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with open(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
            _add_bytes(tar, MANIFEST, manifest_bytes, 0o600)
            for arc, data, mode, uid, gid in entries:
                _add_bytes(tar, arc, data, mode, uid, gid)
        tmp.chmod(0o600)
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    problems = verify_bundle(dest)
    if problems:
        dest.unlink(missing_ok=True)
        raise BundleError("the bundle just built failed verification: " + "; ".join(problems))
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    return BuildResult(dest, digest, dest.stat().st_size, len(entries), redis_note)


def _read_regular(member: Member) -> tuple[bytes, int, int, int]:
    """The bytes, permission bits and owner (uid, gid) of a selected file, read through one
    descriptor opened with ``O_NOFOLLOW`` and checked with ``fstat``. A directory the server can
    write lets it swap a file for a symlink between :func:`select_files` and this read (P-2): a
    symlink, a directory or anything but a regular file is refused, and the mode and owner come
    from the same descriptor."""
    try:
        fd = os.open(member.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as exc:
        raise BundleError(
            f"{member.arcname} is not a regular file any more ({exc.strerror})"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise BundleError(f"{member.arcname} is not a regular file any more")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise BundleError(
                    f"{member.arcname} is over {MAX_FILE_BYTES} bytes (limit {MAX_FILE_BYTES})"
                )
        return b"".join(chunks), info.st_mode & 0o777, info.st_uid, info.st_gid
    finally:
        os.close(fd)


def _add_bytes(
    tar: tarfile.TarFile, name: str, data: bytes, mode: int, uid: int = 0, gid: int = 0
) -> None:
    """One member, owned as the file was: GNU tar run as root on a restore keeps the owner, and the
    DKIM keys and ``pyexchange.env`` must come back readable by the server's account. The names
    are looked up here (a restore finds the account by name, so a new box with another uid still
    gets the right owner); a number that has no name here (a container) is kept as a number."""
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    info.mtime = int(utc_now().timestamp())
    info.uid, info.gid = uid, gid
    try:
        info.uname = pwd.getpwuid(uid).pw_name
    except KeyError:
        info.uname = ""
    try:
        info.gname = grp.getgrgid(gid).gr_name
    except KeyError:
        info.gname = ""
    tar.addfile(info, io.BytesIO(data))


def verify_bundle(
    path: Path,
    *,
    required: tuple[str, ...] = REQUIRED_MEMBERS,
    required_dirs: tuple[str, ...] = REQUIRED_DIRS,
) -> list[str]:
    """Every problem found in a bundle (empty list = a usable restore point).

    Reads the whole archive, so it also proves the gzip/tar layer is intact. Checks: no unsafe
    member names or link/device members; manifest present and every file's size + sha256 matches;
    nothing named ``ssec.key``; the required members and a DKIM key are there."""
    problems: list[str] = []
    seen: dict[str, bytes] = {}
    try:
        with tarfile.open(path, "r:gz") as tar:
            for member in tar:
                name = member.name
                parts = Path(name).parts
                if name.startswith("/") or ".." in parts:
                    problems.append(f"unsafe member name {name!r}")
                    continue
                if not member.isfile():
                    problems.append(f"member {name!r} is not a regular file")
                    continue
                if is_key_file(Path(name).name):
                    problems.append(f"the bundle contains {Path(name).name} (must never)")
                fh = tar.extractfile(member)
                seen[name] = fh.read() if fh else b""
    except (tarfile.TarError, OSError, EOFError) as exc:
        return [f"cannot read the archive: {type(exc).__name__}"]
    raw = seen.get(MANIFEST)
    if raw is None:
        return [*problems, "MANIFEST.json is missing"]
    try:
        manifest = json.loads(raw)
        listed = {f["path"]: f for f in manifest["files"]}
    except (ValueError, KeyError, TypeError):
        return [*problems, "MANIFEST.json is unreadable"]
    for name, entry in sorted(listed.items()):
        data = seen.get(name)
        if data is None:
            problems.append(f"{name} is in the manifest but not in the archive")
        elif len(data) != entry.get("size") or hashlib.sha256(data).hexdigest() != entry.get(
            "sha256"
        ):
            problems.append(f"{name} does not match its manifest checksum")
    for name in sorted(set(seen) - set(listed) - {MANIFEST}):
        problems.append(f"{name} is in the archive but not in the manifest")
    problems.extend(f"required member missing: {r}" for r in required if r not in seen)
    for d in required_dirs:
        if not any(n.startswith(d) for n in seen):
            problems.append(f"nothing under {d}")
    return problems


def extract_bundle(path: Path, dest: Path) -> list[str]:
    """Untar into ``dest`` with the safe ``data`` filter and return the extracted relative paths
    (the drill's proof that a restore works)."""
    with tarfile.open(path, "r:gz") as tar:
        tar.extractall(dest, filter="data")
        return sorted(m.name for m in tar.getmembers() if m.isfile())
