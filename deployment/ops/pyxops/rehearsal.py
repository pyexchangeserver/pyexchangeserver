"""The rehearsal of the blob-store deploy, on a restored copy of the live database.

    cd <a checkout of the release to be deployed>/deployment/ops
    python3 -m pyxops.rehearsal --previous-dir /opt/pyexchangeserver --scratch-root /var/tmp
    python3 -m pyxops.rehearsal --previous-dir ... --scratch-root ... --backup <a dbbackup copy>

It is run **once, before the deploy, by the orchestrator** (never by a subagent), on the box. It
proves design 7.2's points 2, 3, 5 and 6: a restored copy takes the migrations and still passes
``integrity_check`` and ``check-folders`` (by this release and by the previous one); every message
and file is the same bytes before and after the backfill, after the release of the legacy bytes and
after ``unshare-blobs``; the backfill followed by ``unshare-blobs`` is the identity; and the numbers
for the real database (time, WAL written, file sizes, how much is shared, how large the
``item.body`` values are) are on the page.

**The copy.** The latest replica is restored (``drill.restore_latest``), or the backup file named by
``--backup`` is copied, into a new directory made 0700 under ``--scratch-root``. The live database,
its ``-wal`` and ``-shm``, and anything under the live checkout are refused as a source and as a
place to put the copy, and are never opened: the live database is named only so that Litestream
knows which replica to restore and so that these refusals can be made. The directory (the copy, its
``-wal`` and ``-shm``, the copy's own backup, the per-row digests) is **removed when the run ends,
fails, or is interrupted by SIGINT, SIGTERM or SIGHUP**. Killed with SIGKILL nothing can remove it:
what is left is that directory with the whole copy in it (the step then running dies with this
process, so nothing goes on writing into it). The command that removes it is printed first, before
anything is restored.

**The steps** (each timed, with the CPU it used, the WAL it wrote and the file's size after):

 1. ``integrity_check``;
 2. the dump before: a SHA-256 of every message (each item and each outbound row) and every file,
    by row id, as the previous release reads them (the old columns);
 3. the migration to head (``alembic upgrade head`` of this release: M1 and M2);
 4. ``check-folders`` by this release and by the previous one (``--previous-dir``);
 5. ``store-blobs --dry-run``;
 6. ``store-blobs``;
 7. ``check-blobs --deep --compare-legacy``;
 8. the dump after, as this release's code reads them: equal to the dump before, row for row;
 9. the previous release's ``check-folders`` again, and the old columns still dump to the same: the
    legacy bytes were kept;
 10. the copy's own backup (``pyxops.dbbackup``, taken now: the release refuses a backup older than
     the last conversion, as a copy from before step 6 is), ``store-blobs --release-legacy`` with
     it, and the dump equal again;
 11. ``unshare-blobs``: the dump equal again, by the code and by the old columns, and every row in
     the legacy form.

**The probes** (counts only; :data:`PROBES`, and ``--probe NAME=MODULE`` adds one): the sharing
(rows, distinct blobs, the bytes saved), after step 7; at the end, Q4 (the ``item.body`` values over
256 KiB, in size buckets and their total), Q7 (the bytes of files that a message also holds in its
body) and the header shapes.

**What it prints** is counts, sizes, timings, row ids and SHA-256 digests, never a header, a
subject, an address, a file name or a body. Three things keep it so. The engines it makes hide every
bound parameter (``hide_parameters=True``, in :mod:`pyxops.rehearsal_worker`), so an exception
cannot print a value. The output of every command it runs passes through a filter that lets through
only lines of the forms those commands are known to print; every other line, a traceback included,
is counted and not shown (:mod:`pyxops.rehearsal_filter`). And a probe's output must be one JSON
document of counts, or it is not shown at all. The per-row digests stay in the scratch directory;
what is printed is their counts, the row ids that differ, and one digest of each whole dump.

**Every step runs under the capped scope** (``systemd-run --user --scope -p MemoryMax=2G -p
MemorySwapMax=1G``, ``--scope-command``), each in a scope of its own, so that an out-of-memory kill
takes the step and not this process, which is the one that removes the copy. It stops at the first
step that fails, after cleaning up.

Exit status: 0 every step and probe passed | 2 usage | 3 refused before anything was made (a live
path, a missing tool, no room on the disk, no capped scope) | 4 the scratch directory could not be
removed (the command is printed) | 10 the copy could not be made | 10 + N step N failed (11 to 21)
| 30 + I probe I failed or did not print counts only | 70 an unexpected failure of this tool (its
class name is printed, nothing else) | 128 + S interrupted by signal S, after cleaning up.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import os
import re
import resource
import selectors
import shlex
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from . import drill, migrate, newform
from .checks import Thresholds
from .common import Completed, Secrets, Settings, load_secrets, named_db_path
from .rehearsal_filter import (
    ALEMBIC,
    BACKUP_PATH,
    CHECK_BLOBS,
    CHECK_FOLDERS,
    MAX_LINE,
    RELEASE_LEGACY,
    STORE_BLOBS,
    UNSHARE_BLOBS,
    WORKER_ERROR,
    Form,
    LineFilter,
    flatten,
    parse_counts,
)

#: Exit statuses (see the module docstring).
EXIT_REFUSED = 3
EXIT_NOT_REMOVED = 4
EXIT_COPY = 10
EXIT_STEP = 10  # step N is 10 + N
EXIT_PROBE = 30  # probe I is 30 + I
EXIT_INTERNAL = 70

#: The cap every step runs under.
DEFAULT_SCOPE = "systemd-run --user --scope --quiet -p MemoryMax=2G -p MemorySwapMax=1G --"
#: How long one step may take.
STEP_TIMEOUT = 3600.0
#: The signals that end a run cleanly, after the cleaning up.
HANDLED = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
#: The most of a worker's standard output that is read to be judged as a document of counts.
DOCUMENT_LIMIT = 1 << 20
#: The room the run asks for, as a multiple of the live database's size, and a floor.
SPACE_FACTOR = 8
SPACE_FLOOR = 128 * 1024 * 1024

STEP_NAMES = {
    1: "integrity_check",
    2: "dump before",
    3: "migrate to head",
    4: "check-folders, this and the previous release",
    5: "store-blobs --dry-run",
    6: "store-blobs",
    7: "check-blobs --deep --compare-legacy",
    8: "dump after",
    9: "previous release: check-folders, old columns",
    10: "backup, store-blobs --release-legacy",
    11: "unshare-blobs",
}
LAST_STEP = max(STEP_NAMES)


class RefusedError(Exception):
    """The run cannot start, or a path is not one it may use. Nothing has been made."""


class StepFailedError(Exception):
    """A step did not pass: the run stops with that step's status."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class Interrupted(BaseException):
    """A signal that ends the run (a BaseException, so that no ``except Exception`` takes it)."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


# --------------------------------------------------------------------------- #
# What may be touched: the live paths are refused
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Live:
    """What belongs to the live system: its database (and the files SQLite keeps beside it) and its
    checkout. ``database`` is ``None`` when the environment file does not say."""

    database: Path | None
    checkout: Path

    def database_files(self) -> list[Path]:
        if self.database is None:
            return []
        return [
            self.database.with_name(self.database.name + suffix)
            for suffix in ("", "-wal", "-shm", "-journal")
        ]


def same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:  # (one of them is not there)
        return False


def refuse_live(path: Path, live: Live, what: str) -> None:
    """Raise :class:`RefusedError` if ``path`` is the live database, its ``-wal``, ``-shm`` or
    ``-journal``, a link to one of them, anything under the live checkout, or the directory the live
    database is in. Symbolic links are followed; a path that is not there yet is judged by where it
    would be."""
    resolved = path.resolve(strict=False)
    for candidate in live.database_files():
        if resolved == candidate.resolve(strict=False) or same_file(path, candidate):
            raise RefusedError(f"{what} is the live database or a file SQLite keeps beside it")
    checkout = live.checkout.resolve(strict=False)
    if resolved == checkout or resolved.is_relative_to(checkout):
        raise RefusedError(f"{what} is under the live checkout {live.checkout}")
    if live.database is not None and resolved == live.database.resolve(strict=False).parent:
        raise RefusedError(f"{what} is the directory the live database is in")


# --------------------------------------------------------------------------- #
# Probes
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Probe:
    """A count-only question put to the copy after step ``after``. ``argv`` is run with the Python
    of the release (``{db}`` is the copy), and what it prints on standard output must be one JSON
    document of counts (:func:`pyxops.rehearsal_filter.parse_counts`)."""

    name: str
    what: str
    argv: tuple[str, ...]
    after: int


def worker_argv(command: str) -> tuple[str, ...]:
    return ("-m", "pyxops.rehearsal_worker", command, "{db}")


#: The probes that every rehearsal puts. The sharing needs the new form, so it is read at step 7;
#: the others read the same whichever form the copy is in, and are read at the end.
PROBES = (
    Probe("sharing", "rows, distinct blobs and the bytes sharing saves", worker_argv("sharing"), 7),
    Probe(
        "q4-item-body",
        "item.body values over 256 KiB, in size buckets, and their total (question 4)",
        worker_argv("q4"),
        LAST_STEP,
    ),
    Probe(
        "q7-files-in-bodies",
        "the bytes of files that a message also holds in its body (question 7)",
        worker_argv("q7"),
        LAST_STEP,
    ),
    Probe(
        "header-shapes",
        "messages whose header blocks straighten_headers would change, per shape",
        ("-m", "pyexchangeserver.admin.header_shapes", "{db}"),
        LAST_STEP,
    ),
)


def parse_probe_option(text: str) -> Probe:
    """``NAME=MODULE``: a probe module of the release that takes the copy as its one argument
    (``python -m MODULE <copy>``) and prints one JSON document of counts; it runs at the end."""
    name, sep, module = text.partition("=")
    if not sep or not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", name):
        raise argparse.ArgumentTypeError("--probe takes NAME=MODULE, NAME of lower-case letters")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", module):
        raise argparse.ArgumentTypeError(f"--probe {name}: {module!r} is not a module name")
    return Probe(name, f"the probe {module}", ("-m", module, "{db}"), LAST_STEP)


# --------------------------------------------------------------------------- #
# The WAL
# --------------------------------------------------------------------------- #

WAL_HEADER = 32
WAL_FRAME_HEADER = 24


def wal_written(database: Path) -> int | None:
    """The bytes of the valid frames of the database's write-ahead log: every frame whose salts are
    the log's, until the first that is not. 0 if there is no log; ``None`` if it cannot be read."""
    wal = database.with_name(database.name + "-wal")
    try:
        with wal.open("rb") as log:
            header = log.read(WAL_HEADER)
            if len(header) < WAL_HEADER:
                return 0
            page_size = struct.unpack(">I", header[8:12])[0]
            salt = header[16:24]
            size = wal.stat().st_size
            frames = 0
            offset = WAL_HEADER
            while offset + WAL_FRAME_HEADER + page_size <= size:
                log.seek(offset)
                frame_header = log.read(WAL_FRAME_HEADER)
                if len(frame_header) < WAL_FRAME_HEADER or frame_header[8:16] != salt:
                    break
                frames += 1
                offset += WAL_FRAME_HEADER + page_size
            return frames * (WAL_FRAME_HEADER + page_size)
    except FileNotFoundError:
        return 0
    except (OSError, struct.error):
        return None


class WalTap:
    """Keeps SQLite from restarting the log while a step runs, so that the frames the step writes
    are all still in it at the end and can be counted.

    SQLite restarts the write-ahead log from its first frame once every frame is checkpointed and no
    reader is using it, and the commands here checkpoint as they go (``wal_autocheckpoint``): the
    size of the file after a step says how much it held at most, not how much the step wrote. A
    reader that holds a snapshot on the copy for the length of the step stops the restart (and the
    checkpoint behind its snapshot). This one reads one row of ``sqlite_master`` and nothing else.
    Before the step the log is emptied; after it the reader lets go and the log is checkpointed into
    the file, so the size the file has after the step is the size it is left with.
    """

    def __init__(self, database: Path) -> None:
        self.database = database
        self.connection: sqlite3.Connection | None = None
        self.written: int | None = None
        self.busy = False

    @staticmethod
    def checkpoint(connection: sqlite3.Connection) -> bool:
        """Truncate the log; ``True`` if SQLite could not (another connection is in the way)."""
        return bool(connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])

    def __enter__(self) -> WalTap:
        connection = sqlite3.connect(self.database, isolation_level=None, timeout=60)
        self.connection = connection
        self.busy = self.checkpoint(connection)
        connection.execute("BEGIN")
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return self

    def finish(self) -> None:
        """Count what the step wrote, let go of the snapshot and checkpoint."""
        connection = self.connection
        if connection is None:
            return
        self.written = None if self.busy else wal_written(self.database)
        with contextlib.suppress(sqlite3.Error):
            connection.execute("ROLLBACK")
            self.checkpoint(connection)
        connection.close()
        self.connection = None

    def __exit__(self, *_: object) -> None:
        self.finish()


# --------------------------------------------------------------------------- #
# The dumps
# --------------------------------------------------------------------------- #


@dataclass
class DumpDiff:
    """How two dump files differ: rows whose bytes differ, rows only the first has, rows only the
    second has. Each is a table, an id and, for a changed row, sizes and digests: nothing more."""

    rows_before: int = 0
    rows_after: int = 0
    changed: list[tuple[str, int, str, str, str, str]] = field(default_factory=list)
    missing: list[tuple[str, int]] = field(default_factory=list)
    extra: list[tuple[str, int]] = field(default_factory=list)

    @property
    def equal(self) -> bool:
        return not (self.changed or self.missing or self.extra)

    @property
    def differing(self) -> int:
        return len(self.changed) + len(self.missing) + len(self.extra)


def _dump_lines(path: Path) -> Iterator[tuple[str, int, str, str]]:
    with path.open("r", encoding="ascii") as handle:
        for line in handle:
            table, row_id, length, digest = line.rstrip("\n").split("\t")
            yield table, int(row_id), length, digest


def compare_dumps(before: Path, after: Path) -> DumpDiff:
    """Compare two dump files row by row (both are in table and id order), holding neither."""
    diff = DumpDiff()
    left, right = _dump_lines(before), _dump_lines(after)
    a, b = next(left, None), next(right, None)
    while a is not None or b is not None:
        if a is not None and b is not None and (a[0], a[1]) == (b[0], b[1]):
            diff.rows_before += 1
            diff.rows_after += 1
            if (a[2], a[3]) != (b[2], b[3]):
                diff.changed.append((a[0], a[1], a[2], a[3][:12], b[2], b[3][:12]))
            a, b = next(left, None), next(right, None)
        elif a is not None and (b is None or (a[0], a[1]) < (b[0], b[1])):
            diff.rows_before += 1
            diff.missing.append((a[0], a[1]))
            a = next(left, None)
        elif b is not None:
            diff.rows_after += 1
            diff.extra.append((b[0], b[1]))
            b = next(right, None)
    return diff


# --------------------------------------------------------------------------- #
# Running a command
# --------------------------------------------------------------------------- #


@dataclass
class Ran:
    """What a command did: its exit status, the lines of known forms it printed, how many other
    lines it printed (they are not kept), and, for a command whose output is a document, that."""

    code: int
    shown: list[str] = field(default_factory=list)
    withheld: int = 0
    elided: int = 0
    document: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out


def _die_with_parent() -> None:
    """In the child, before it runs: have the kernel kill it when this process dies, so that a
    driver killed with SIGKILL does not leave a step writing into a directory nobody removes."""
    with contextlib.suppress(Exception):
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, int(signal.SIGKILL), 0, 0, 0)  # PR_SET_PDEATHSIG


class StepRunner:
    """Runs one command under the capped scope, reads both its streams as bytes without keeping
    them, and returns what the filter let through. The command is a session of its own, so that a
    signal for this process reaches it only through :meth:`stop`."""

    def __init__(self, scope: Sequence[str]) -> None:
        self.scope = tuple(scope)
        self.child: subprocess.Popen[bytes] | None = None
        #: The lines the last command run through :meth:`as_runner` printed (none is shown).
        self.last_withheld = 0

    def stop(self, grace: float = 10.0) -> None:
        """End the command that is running (its whole process group): asked, then killed."""
        child = self.child
        if child is None or child.poll() is not None:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(child.pid, sig)
            try:
                child.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                continue

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        timeout: float,
        forms: Sequence[Form],
        document: bool = False,
    ) -> Ran:
        """Run ``argv`` (after the scope). The lines of ``forms`` are shown; with ``document`` the
        whole of standard output is kept (up to 1 MiB) instead of filtered, to be judged as a
        document of counts."""
        selected = LineFilter(forms)
        kept = bytearray()
        overflowed = False
        try:
            child = subprocess.Popen(
                [*self.scope, *argv],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=dict(env),
                cwd=cwd,
                start_new_session=True,
                preexec_fn=_die_with_parent,
            )
        except OSError:
            return Ran(127)
        self.child = child
        timed_out = False

        def take(stream: str, raw: bytes) -> None:
            nonlocal overflowed
            if stream == "out" and document:
                if len(kept) + len(raw) < DOCUMENT_LIMIT:
                    kept.extend(raw + b"\n")
                else:
                    overflowed = True
                return
            selected.feed(raw.decode("utf-8", "replace").rstrip("\r"))

        try:
            assert child.stdout is not None and child.stderr is not None
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ, "out")
                selector.register(child.stderr, selectors.EVENT_READ, "err")
                pending = {"out": b"", "err": b""}
                skipping = {"out": False, "err": False}  # inside a line too long to be kept
                deadline = time.monotonic() + timeout
                while selector.get_map():
                    left = deadline - time.monotonic()
                    if left <= 0:
                        timed_out = True
                        break
                    for key, _events in selector.select(timeout=min(left, 1.0)):
                        stream = str(key.data)
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            if pending[stream]:
                                take(stream, pending[stream])
                                pending[stream] = b""
                            continue
                        if skipping[stream]:  # (the rest of that line is dropped, to its end)
                            _dropped, newline, chunk = chunk.partition(b"\n")
                            if not newline:
                                continue
                            skipping[stream] = False
                        *lines, rest = (pending[stream] + chunk).split(b"\n")
                        for raw in lines:
                            take(stream, raw)
                        as_document = stream == "out" and document
                        if len(rest) > (DOCUMENT_LIMIT if as_document else MAX_LINE):
                            # (a line that long is no line of a known form, nor a document)
                            selected.withheld += 1
                            overflowed = overflowed or as_document
                            skipping[stream] = True
                            rest = b""
                        pending[stream] = rest
            if timed_out:
                self.stop()
            else:
                try:
                    child.wait(timeout=max(1.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    timed_out = True
                    self.stop()
        finally:
            self.stop()
            for stream_file in (child.stdout, child.stderr):
                if stream_file is not None:
                    with contextlib.suppress(OSError):
                        stream_file.close()
            self.child = None
        code = 124 if timed_out else (child.returncode if child.returncode is not None else 1)
        return Ran(
            int(code),
            selected.shown,
            selected.withheld,
            selected.elided,
            "" if overflowed else kept.decode("utf-8", "replace"),
            timed_out,
        )

    def as_runner(self, cwd: Path) -> Callable[..., Completed]:
        """The shape ``drill.restore_latest`` takes (``runner(cmd, timeout=, env=)``): the command
        runs under the cap, and every line it prints is counted and none is shown."""

        def runner(
            cmd: list[str],
            *,
            timeout: float = 60.0,
            env: Mapping[str, str] | None = None,
            cwd: Path | str | None = cwd,
        ) -> Completed:
            ran = self.run(cmd, env=env or {}, cwd=Path(cwd or "."), timeout=timeout, forms=())
            self.last_withheld = ran.withheld
            return Completed(ran.code, "", "")

        return runner


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


def size_text(count: int | None) -> str:
    if count is None:
        return "n/a"
    if count >= 1 << 20:
        return f"{count / (1 << 20):.1f} MiB"
    if count >= 1 << 10:
        return f"{count / (1 << 10):.1f} KiB"
    return f"{count} B"


def tree_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


def children_cpu() -> float:
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


@dataclass
class Outcome:
    """What a step found: whether it passed, a headline, and the lines it shows."""

    ok: bool
    headline: str
    lines: list[str] = field(default_factory=list)
    withheld: int = 0


@dataclass
class Figures:
    """One step's measures."""

    name: str
    ok: bool
    seconds: float
    cpu: float
    wal: int | None
    file: int
    scratch: int


@dataclass(frozen=True)
class Plan:
    """What was asked."""

    release: Path
    previous: Path
    scratch_root: Path
    backup: Path | None
    scope: tuple[str, ...]
    timeout: float
    probes: tuple[Probe, ...]
    disk_limit: float


class Rehearsal:
    """One run: the scratch directory, the copy, the steps and the probes."""

    def __init__(
        self,
        plan: Plan,
        settings: Settings,
        secrets: Secrets,
        live: Live,
        runner: StepRunner,
        restore: Callable[..., Completed],
        scratch: Path,
        out: IO[str],
    ) -> None:
        self.plan = plan
        self.settings = settings
        self.secrets = secrets
        self.live = live
        self.runner = runner
        self.restore = restore
        self.directory = scratch
        self.out = out
        self.figures: list[tuple[str, Figures]] = []
        self.started = time.monotonic()
        self.before: Path | None = None
        self.before_digest = ""

    @property
    def copy(self) -> Path:
        return self.directory / "copy.db"

    @property
    def digests(self) -> Path:
        return self.directory / "digests"

    def say(self, line: str = "") -> None:
        print(line, file=self.out, flush=True)

    def header(self) -> None:
        self.say(
            "rehearsal of the blob-store migration and backfill on a restored copy of the live "
            "database: counts, sizes, timings, row ids and digests only"
        )
        self.say(f"release:  {checkout_text(self.plan.release)}")
        self.say(f"previous: {checkout_text(self.plan.previous)}")
        for line in (
            f"scratch:  {self.directory} (mode 0700): the copy, its -wal and -shm, the copy's own",
            "          backup and the per-row digests. They are removed when the run ends, fails,",
            "          or is interrupted (SIGINT, SIGTERM, SIGHUP). Killed with SIGKILL nothing",
            "          can remove them: the directory stays, with the whole copy in it (the step",
            "          that was running dies with this process). Then remove it with:",
            f"              rm -rf -- {shlex.quote(str(self.directory))}",
        ):
            self.say(line)
        scope = " ".join(self.plan.scope) if self.plan.scope else "(none: --no-scope)"
        self.say(f"capped scope: {scope}")
        self.say()

    # -- commands --------------------------------------------------------------------------

    def environment(self, *, ops: bool = False) -> dict[str, str]:
        """The environment of a step: the copy as the one database, nothing of the box's own."""
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": os.environ.get("HOME") or str(Path.home()),
            "PYEXCHANGE_DATABASE_URL": f"sqlite:///{self.copy}",
        }
        for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG", "LC_ALL"):
            if key in os.environ:
                env[key] = os.environ[key]
        if ops:
            env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def admin(self, directory: Path, *arguments: str, forms: Sequence[Form]) -> Ran:
        """``<directory>/.venv/bin/pyexchange-admin`` on the copy, run from the scratch directory
        (were ``PYEXCHANGE_DATABASE_URL`` ever missing, the database it would find there is an
        empty one in the scratch directory, not the live one)."""
        return self.runner.run(
            [str(directory / ".venv" / "bin" / "pyexchange-admin"), *arguments],
            env=self.environment(),
            cwd=self.directory,
            timeout=self.plan.timeout,
            forms=forms,
        )

    def python(self, *arguments: str, forms: Sequence[Form], document: bool = False) -> Ran:
        """The release's Python, with this package on its path."""
        return self.runner.run(
            [str(self.plan.release / ".venv" / "bin" / "python"), *arguments],
            env=self.environment(ops=True),
            cwd=self.directory,
            timeout=self.plan.timeout,
            forms=forms,
            document=document,
        )

    def worker(self, command: str, *arguments: str) -> tuple[Ran, dict[str, Any] | None]:
        """A worker of :mod:`pyxops.rehearsal_worker`, and its document if it is counts only."""
        ran = self.python(
            "-m",
            "pyxops.rehearsal_worker",
            command,
            *arguments,
            forms=WORKER_ERROR,
            document=True,
        )
        return ran, (parse_counts(ran.document) if ran.ok else None)

    # -- measuring -------------------------------------------------------------------------

    def measured(self, number: int | str, name: str, body: Callable[[], Outcome]) -> Outcome:
        """Run a step with the WAL tap on the copy, and put its figures on the page."""
        before_cpu = children_cpu()
        began = time.monotonic()
        tap = WalTap(self.copy)
        with tap:
            outcome = body()
            tap.finish()
        figures = Figures(
            name,
            outcome.ok,
            time.monotonic() - began,
            children_cpu() - before_cpu,
            tap.written,
            self.copy.stat().st_size if self.copy.exists() else 0,
            tree_bytes(self.directory),
        )
        self.figures.append((str(number), figures))
        self.show(number, name, outcome, figures)
        return outcome

    def show(self, number: int | str, name: str, outcome: Outcome, figures: Figures) -> None:
        label = f"{number:>2}" if isinstance(number, int) else number
        self.say(f"[{label}] {name}: {'ok' if outcome.ok else 'FAILED'}")
        self.say(f"     {outcome.headline}")
        for line in outcome.lines:
            self.say(f"       | {line}")
        if outcome.withheld:
            self.say(f"       ({outcome.withheld:,} other lines were printed and are not shown)")
        self.say(
            f"     time {figures.seconds:.1f} s (cpu {figures.cpu:.1f} s), "
            f"WAL written {size_text(figures.wal)}, file after {size_text(figures.file)}, "
            f"scratch directory {size_text(figures.scratch)}"
        )

    # -- the whole -------------------------------------------------------------------------

    def run_steps(self) -> None:
        steps: dict[int, Callable[[], Outcome]] = {
            1: self.step1,
            2: self.step2,
            3: self.step3,
            4: self.step4,
            5: self.step5,
            6: self.step6,
            7: self.step7,
            8: self.step8,
            9: self.step9,
            10: self.step10,
            11: self.step11,
        }
        for number, body in steps.items():
            if not self.measured(number, STEP_NAMES[number], body).ok:
                raise StepFailedError(EXIT_STEP + number)
            for index, probe in enumerate(self.plan.probes, start=1):
                if (
                    probe.after == number
                    and not self.measured(f"P{index}", probe.name, lambda p=probe: self.probe(p)).ok
                ):
                    raise StepFailedError(EXIT_PROBE + index)

    def probe(self, probe: Probe) -> Outcome:
        argv = [str(self.copy) if part == "{db}" else part for part in probe.argv]
        ran = self.python(*argv, forms=WORKER_ERROR, document=True)
        document = parse_counts(ran.document) if ran.ok else None
        if document is None:
            why = (
                f"exit status {ran.code}"
                if not ran.ok
                else "its output is not one document of counts, and is not shown"
            )
            return Outcome(False, f"{probe.what}: {why}", ran.shown, ran.withheld)
        lines = [f"{name} = {value}" for name, value in flatten(document)]
        return Outcome(True, probe.what, lines + ran.shown, ran.withheld)

    # -- the steps -------------------------------------------------------------------------

    def step1(self) -> Outcome:
        ran, document = self.worker("integrity", str(self.copy))
        if document is None or set(document) != {
            "problems",
            "pages",
            "page_size",
            "freelist_pages",
        }:
            return Outcome(False, f"no answer (exit status {ran.code})", ran.shown, ran.withheld)
        ok = document["problems"] == 0
        found = "ok" if ok else f"{document['problems']:,} problems"
        return Outcome(
            ok,
            f"{found}: {document['pages']:,} pages of {document['page_size']:,} bytes, "
            f"{document['freelist_pages']:,} free",
            ran.shown,
            ran.withheld,
        )

    def dump(self, name: str, reader: str) -> tuple[Path, dict[str, Any] | None, Ran]:
        out = self.digests / f"{name}.tsv"
        ran, document = self.worker("dump", str(self.copy), str(out), "--reader", reader)
        if document is None or set(document) != {"rows", "bytes", "without_bytes", "digest"}:
            document = None
        return out, document, ran

    @staticmethod
    def dump_text(document: dict[str, Any]) -> str:
        tables = ", ".join(
            f"{table} {count:,} rows ({document['bytes'][table]:,} bytes)"
            for table, count in document["rows"].items()
        )
        return f"{tables}; {document['without_bytes']:,} hold no bytes; digest {document['digest']}"

    def step2(self) -> Outcome:
        out, document, ran = self.dump("1-before", "auto")
        if document is None:
            return Outcome(False, f"no dump (exit status {ran.code})", ran.shown, ran.withheld)
        self.before, self.before_digest = out, str(document["digest"])
        text = f"as the previous release reads them (the old columns): {self.dump_text(document)}"
        return Outcome(True, text, ran.shown, ran.withheld)

    def revisions(self) -> tuple[str, str, str]:
        """``(state, current, head)`` of the copy against the release's migrations."""
        env_file = self.directory / "rehearsal.env"
        if not env_file.exists():
            env_file.write_text(
                f"PYEXCHANGE_DATABASE_URL=sqlite:///{self.copy}\n", encoding="utf-8"
            )
            env_file.chmod(0o600)
        return migrate.plan(self.plan.release, env_file)

    def step3(self) -> Outcome:
        state, current, head = self.revisions()
        if state not in ("pending", "current"):
            return Outcome(
                False, f"the copy is {state}: at {current}, this release's head is {head}"
            )
        ran = self.runner.run(
            [str(self.plan.release / ".venv" / "bin" / "alembic"), "upgrade", "head"],
            env=self.environment(),
            cwd=self.plan.release,
            timeout=self.plan.timeout,
            forms=ALEMBIC,
        )
        state_after, after, _ = self.revisions()
        return Outcome(
            ran.ok and state_after == "current",
            f"{current} -> {after} (this release's head: {head}; exit status {ran.code})",
            ran.shown,
            ran.withheld,
        )

    def folders(self, directory: Path, label: str) -> tuple[bool, list[str], int]:
        ran = self.admin(directory, "check-folders", forms=CHECK_FOLDERS)
        lines = [f"{label}: {line}" for line in ran.shown]
        if not ran.ok:
            lines.append(f"{label}: exit status {ran.code}")
        return ran.ok, lines, ran.withheld

    def step4(self) -> Outcome:
        ok_new, lines_new, held_new = self.folders(self.plan.release, "this release")
        ok_old, lines_old, held_old = self.folders(self.plan.previous, "previous release")
        return Outcome(
            ok_new and ok_old,
            "both releases read the migrated copy",
            lines_new + lines_old,
            held_new + held_old,
        )

    def blobs(self, headline: str, ran: Ran) -> Outcome:
        return Outcome(ran.ok, f"{headline} (exit status {ran.code})", ran.shown, ran.withheld)

    def step5(self) -> Outcome:
        ran = self.admin(self.plan.release, "store-blobs", "--dry-run", forms=STORE_BLOBS)
        return self.blobs("the backfill's dry run", ran)

    def step6(self) -> Outcome:
        ran = self.admin(self.plan.release, "store-blobs", forms=STORE_BLOBS)
        return self.blobs("the backfill", ran)

    def step7(self) -> Outcome:
        ran = self.admin(
            self.plan.release, "check-blobs", "--deep", "--compare-legacy", forms=CHECK_BLOBS
        )
        return self.blobs("the deep audit, and the new form against the legacy bytes", ran)

    def compare(self, name: str, reader: str, label: str) -> tuple[bool, str, list[str], int]:
        """Dump with ``reader`` and compare with the dump before: ``(equal, text, lines, held)``."""
        assert self.before is not None
        out, document, ran = self.dump(name, reader)
        if document is None:
            return False, f"{label}: no dump (exit status {ran.code})", ran.shown, ran.withheld
        diff = compare_dumps(self.before, out)
        verdict = "all equal" if diff.equal else f"{diff.differing:,} DIFFER"
        same = (
            " (the digest of the dump before)" if document["digest"] == self.before_digest else ""
        )
        text = (
            f"{label}: {diff.rows_after:,} rows against {diff.rows_before:,} before, {verdict}; "
            f"digest {document['digest']}{same}"
        )
        lines = list(ran.shown)
        for table, row_id, was, was_digest, now, now_digest in diff.changed[:20]:
            lines.append(
                f"{table} {row_id}: {was} bytes, sha256 {was_digest}... before; "
                f"{now} bytes, sha256 {now_digest}... after"
            )
        lines.extend(f"{t} {i}: in the dump before only" for t, i in diff.missing[:20])
        lines.extend(f"{t} {i}: in the dump after only" for t, i in diff.extra[:20])
        if diff.differing > 20:
            lines.append(f"... and {diff.differing - 20:,} more rows differ")
        return diff.equal, text, lines, ran.withheld

    def step8(self) -> Outcome:
        equal, text, lines, withheld = self.compare("2-after-backfill", "code", "as the code reads")
        return Outcome(equal, text, lines, withheld)

    def step9(self) -> Outcome:
        folders_ok, lines, held = self.folders(self.plan.previous, "previous release")
        equal, text, more, more_held = self.compare("3-old-columns", "legacy", "the old columns")
        return Outcome(folders_ok and equal, text, lines + more, held + more_held)

    def step10(self) -> Outcome:
        made = self.python(
            "-m",
            "pyxops.dbbackup",
            "--db",
            str(self.copy),
            "--dest-dir",
            str(self.directory / "backup"),
            "--label",
            "before-release-legacy",
            forms=BACKUP_PATH,
        )
        backup = Path(made.shown[0]) if made.ok and len(made.shown) == 1 else None
        if backup is None or not backup.is_file() or backup.parent != self.directory / "backup":
            return Outcome(False, f"the copy's own backup was not made (exit status {made.code})")
        ran = self.admin(
            self.plan.release,
            "store-blobs",
            "--release-legacy",
            "--i-have-a-fresh-backup",
            str(backup),
            forms=RELEASE_LEGACY,
        )
        lines = [f"backup of the copy: {size_text(backup.stat().st_size)}", *ran.shown]
        if not ran.ok:
            headline = f"the release of the legacy bytes (exit status {ran.code})"
            return Outcome(False, headline, lines, ran.withheld)
        equal, text, more, held = self.compare("4-after-release", "code", "as the code reads")
        return Outcome(equal, text, lines + more, ran.withheld + held)

    def step11(self) -> Outcome:
        ran = self.admin(self.plan.release, "unshare-blobs", forms=UNSHARE_BLOBS)
        lines = list(ran.shown)
        if not ran.ok:
            return Outcome(False, f"the way back (exit status {ran.code})", lines, ran.withheld)
        equal_code, text, more_code, held_code = self.compare(
            "5-after-unshare", "code", "as the code reads"
        )
        equal_old, text_old, more_old, held_old = self.compare(
            "6-old-columns", "legacy", "the old columns"
        )
        remaining = newform.count_new_form(self.copy)
        legacy = sum(remaining.values()) == 0
        lines.extend(more_code + more_old)
        lines.append(text_old)
        lines.append(
            "rows in the new form: " + ", ".join(f"{k} {n:,}" for k, n in remaining.items())
        )
        return Outcome(
            equal_code and equal_old and legacy,
            text + ("" if legacy else "; ROWS ARE STILL IN THE NEW FORM"),
            lines,
            ran.withheld + held_code + held_old,
        )

    # -- the copy --------------------------------------------------------------------------

    def make_copy(self) -> None:
        """Restore the latest replica, or copy the backup named, to ``copy.db`` (mode 0600, in WAL
        mode as the live file is). Step 0."""
        began = time.monotonic()
        before_cpu = children_cpu()
        self.digests.mkdir(mode=0o700)
        refuse_live(self.copy, self.live, "the copy")
        withheld = 0
        if self.plan.backup is not None:
            shutil.copyfile(self.plan.backup, self.copy)
            how = f"copied the backup {self.plan.backup.name}"
        else:
            assert self.live.database is not None
            done = drill.restore_latest(
                self.settings, self.secrets, self.live.database, self.copy, self.restore
            )
            withheld = self.runner.last_withheld
            if not (done.ok and self.copy.is_file()):
                self.say(f"[ 0] the copy: FAILED: the restore exited {done.returncode}")
                self.say(
                    f"     the {withheld:,} lines it printed are not shown: run the same restore "
                    "by hand to read its error (docs/operations.md, Restoring 5.1)"
                )
                raise StepFailedError(EXIT_COPY)
            how = "restored the latest replica"
        self.copy.chmod(0o600)
        with contextlib.closing(
            sqlite3.connect(self.copy, isolation_level=None, timeout=60)
        ) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        figures = Figures(
            "the copy",
            True,
            time.monotonic() - began,
            children_cpu() - before_cpu,
            None,
            self.copy.stat().st_size,
            tree_bytes(self.directory),
        )
        self.figures.append(("0", figures))
        self.say(f"[ 0] the copy: ok\n     {how}")
        if withheld:
            self.say(f"       ({withheld:,} lines printed by the restore are not shown)")
        self.say(
            f"     time {figures.seconds:.1f} s (cpu {figures.cpu:.1f} s), "
            f"file {size_text(figures.file)}, scratch directory {size_text(figures.scratch)}"
        )

    def summary(self, status: int) -> None:
        self.say()
        self.say("figures (step, seconds, cpu seconds, WAL written, file after):")
        for number, f in self.figures:
            self.say(
                f"  {number:>3}  {f.name[:44]:<44} {'ok' if f.ok else 'FAILED':<6}"
                f"{f.seconds:>8.1f} {f.cpu:>8.1f}  {size_text(f.wal):>10}  {size_text(f.file):>10}"
            )
        elapsed = time.monotonic() - self.started
        if status == 0:
            self.say(f"rehearsal: every step and probe passed, in {elapsed:.0f} s.")
        else:
            self.say(f"rehearsal: stopped with exit status {status}, after {elapsed:.0f} s.")


# --------------------------------------------------------------------------- #
# Checks before anything is made
# --------------------------------------------------------------------------- #


def check_release(directory: Path) -> None:
    for part in (
        ".venv/bin/python",
        ".venv/bin/pyexchange-admin",
        ".venv/bin/alembic",
        "alembic.ini",
    ):
        if not (directory / part).exists():
            raise RefusedError(
                f"the release checkout {directory} has no {part} (uv sync --frozen there)"
            )
    if not (directory / "migrations" / "versions").is_dir():
        raise RefusedError(f"the release checkout {directory} has no migrations/versions")


def check_previous(directory: Path, release: Path) -> None:
    if not (directory / ".venv" / "bin" / "pyexchange-admin").exists():
        raise RefusedError(f"the previous release {directory} has no .venv/bin/pyexchange-admin")
    if directory.resolve() == release.resolve():
        raise RefusedError(
            "the previous release and the release are the same checkout: the previous release's "
            "check-folders would prove nothing (the live checkout is the previous release)"
        )


def check_backup(path: Path, live: Live) -> None:
    refuse_live(path, live, "the backup")
    if not path.is_file():
        raise RefusedError(f"the backup {path} is not a file")
    wal = path.with_name(path.name + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise RefusedError(
            "the backup has a write-ahead log with changes in it beside it: it is a database in "
            "use and not a copy (take one with python -m pyxops.dbbackup)"
        )
    with path.open("rb") as handle:
        if handle.read(16) != b"SQLite format 3\x00":
            raise RefusedError(f"the backup {path} is not a SQLite database")


def projected_percent(root: Path, need: int) -> float:
    """The disk's use if ``need`` more bytes were written, counted as the monitor counts it."""
    usage = shutil.disk_usage(root)
    return 100.0 * (usage.used + need) / (usage.used + usage.free)


def checkout_text(directory: Path) -> str:
    """``<path> @ <short sha> (clean | N uncommitted changes)``: which code, not what it holds."""

    def git(*args: str) -> str | None:
        try:
            # (--no-optional-locks: `git status` would else refresh the live checkout's index)
            done = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(directory), *args],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    sha = git("rev-parse", "--short=10", "HEAD")
    status = git("status", "--porcelain")
    if status is None:
        changes = "unknown"
    else:
        changes = f"{len(status.splitlines())} uncommitted changes" if status else "clean"
    return f"{directory} @ {sha or 'unknown'} ({changes})"


# --------------------------------------------------------------------------- #
# The command line
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pyxops.rehearsal",
        description="Rehearse the blob-store migration and backfill on a restored copy of the live "
        "database: counts, sizes, timings, row ids and digests only; the copy is deleted.",
        epilog="Exit status: 0 passed | 2 usage | 3 refused before anything was made | 4 the "
        "scratch directory could not be removed | 10 the copy | 10+N step N (11-21) | 30+I probe I "
        "| 70 an unexpected failure | 128+S a signal. See the module docstring.",
    )
    parser.add_argument(
        "--previous-dir",
        type=Path,
        required=True,
        help="the checkout of the previous release (on the box: the live checkout); its "
        "pyexchange-admin runs check-folders on the copy",
    )
    parser.add_argument(
        "--scratch-root",
        type=Path,
        required=True,
        help="where the 0700 directory of the copy is made (deleted when the run ends)",
    )
    parser.add_argument(
        "--release-dir",
        type=Path,
        help="the checkout of the release to be deployed (default: the checkout this file is in)",
    )
    parser.add_argument(
        "--backup",
        type=Path,
        help="copy this backup file (a pyxops.dbbackup copy) instead of restoring the latest "
        "replica",
    )
    parser.add_argument(
        "--scope-command",
        default=DEFAULT_SCOPE,
        help=f"what every step is run under (default: {DEFAULT_SCOPE!r})",
    )
    parser.add_argument(
        "--no-scope",
        action="store_true",
        help="run the steps without the memory cap (never on the box; for a machine with no "
        "user manager)",
    )
    parser.add_argument("--step-timeout", type=float, default=STEP_TIMEOUT, metavar="SECONDS")
    parser.add_argument(
        "--disk-limit-percent",
        type=float,
        default=None,
        help="refuse to start if the disk would pass this use (default: the monitor's threshold)",
    )
    parser.add_argument(
        "--probe",
        action="append",
        default=[],
        type=parse_probe_option,
        metavar="NAME=MODULE",
        help="also run python -m MODULE <copy> at the end; its output must be one JSON document of "
        "counts (repeatable)",
    )
    return parser


def default_release_dir() -> Path | None:
    """The checkout this file is in (``<checkout>/deployment/ops/pyxops/rehearsal.py``), if it is
    one."""
    candidate = Path(__file__).resolve().parents[3]
    return candidate if (candidate / "alembic.ini").is_file() else None


@dataclass
class Held:
    """What a run has made that must be removed: the scratch directory."""

    scratch: Path | None = None


def execute(
    plan: Plan,
    settings: Settings,
    secrets: Secrets,
    live: Live,
    runner: StepRunner,
    restore: Callable[..., Completed] | None,
    out: IO[str],
    held: Held,
) -> int:
    """Check, make the copy, run the steps; the exit status. A signal ends it with
    :class:`Interrupted`; ``held.scratch`` is set as soon as the directory exists."""
    try:
        if live.database is None:
            raise RefusedError(
                "cannot tell which file is the live database (PYEXCHANGE_DATABASE_URL in "
                f"{settings.app_env_file}), so cannot promise to leave it alone"
            )
        check_release(plan.release)
        check_previous(plan.previous, plan.release)
        if not plan.scratch_root.is_dir():
            raise RefusedError(f"the scratch root {plan.scratch_root} is not a directory")
        refuse_live(plan.scratch_root, live, "the scratch root")
        if plan.backup is not None:
            check_backup(plan.backup, live)
        size = 0
        for source in (live.database, plan.backup):
            with contextlib.suppress(OSError):
                size = max(size, source.stat().st_size if source is not None else 0)
        need = max(SPACE_FLOOR, SPACE_FACTOR * size)
        if projected_percent(plan.scratch_root, need) >= plan.disk_limit:
            raise RefusedError(
                f"the disk would pass {plan.disk_limit:.0f}% with the {size_text(need)} the run "
                "may need in the scratch root (the commands wait at that mark)"
            )
        if plan.scope:
            ping = runner.run(["true"], env=os.environ, cwd=plan.scratch_root, timeout=60, forms=())
            if not ping.ok:
                raise RefusedError(
                    f"the capped scope cannot be started (`{' '.join(plan.scope)} true` exited "
                    f"{ping.code}); --scope-command names another, --no-scope drops the cap"
                )
    except RefusedError as why:
        print(f"refused: {why}", file=out, flush=True)
        return EXIT_REFUSED

    # The directory, and the knowledge of it, come into being together: a signal that lands between
    # the two would leave a copy of the mail that nothing removes.
    signal.pthread_sigmask(signal.SIG_BLOCK, HANDLED)
    try:
        held.scratch = Path(tempfile.mkdtemp(prefix="pyx-rehearsal-", dir=plan.scratch_root))
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, HANDLED)
    scratch = held.scratch
    scratch.chmod(0o700)
    tempfile.tempdir = str(scratch)
    rehearsal = Rehearsal(
        plan, settings, secrets, live, runner, restore or runner.as_runner(scratch), scratch, out
    )
    rehearsal.header()
    status = 0
    try:
        rehearsal.make_copy()
        rehearsal.run_steps()
    except StepFailedError as failed:
        status = failed.status
    rehearsal.summary(status)
    return status


def cleanup(runner: StepRunner, scratch: Path | None) -> bool:
    """End the command that is running and remove the scratch directory, with the signals ignored.
    ``True`` if the directory is gone."""
    for sig in HANDLED:
        signal.signal(sig, signal.SIG_IGN)
    runner.stop()
    tempfile.tempdir = None
    if scratch is None:
        return True
    for _attempt in range(5):
        shutil.rmtree(scratch, ignore_errors=True)
        if not scratch.exists():
            return True
        time.sleep(0.2)
    return False


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    restore: Callable[..., Completed] | None = None,
    runner: StepRunner | None = None,
    out: IO[str] | None = None,
) -> int:
    """Run the rehearsal. ``settings`` (default: from the environment, as the weekly drill's),
    ``restore`` (the shape ``drill.restore_latest`` takes), ``runner`` and ``out`` are the seams a
    test uses."""
    out = out or sys.stdout
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = settings or Settings.from_env()
    release = args.release_dir or default_release_dir()
    if release is None:
        parser.error("--release-dir is needed (this file is not in a checkout)")
    if args.step_timeout <= 0:
        parser.error("--step-timeout must be positive")

    def absolute(path: Path) -> Path:
        # (the commands run from the scratch directory: a relative path would mean another place)
        return Path(os.path.abspath(path))

    plan = Plan(
        release=absolute(release),
        previous=absolute(args.previous_dir),
        scratch_root=absolute(args.scratch_root),
        backup=absolute(args.backup) if args.backup else None,
        scope=() if args.no_scope else tuple(shlex.split(args.scope_command)),
        timeout=args.step_timeout,
        probes=(*PROBES, *args.probe),
        disk_limit=(
            args.disk_limit_percent
            if args.disk_limit_percent is not None
            else Thresholds().disk_percent
        ),
    )
    live = Live(named_db_path(settings), settings.app_dir)
    step_runner = runner or StepRunner(plan.scope)
    secrets = load_secrets(settings)
    held = Held()
    status = 0
    interrupted: int | None = None

    def on_signal(signum: int, _frame: object) -> None:
        for sig in HANDLED:  # (the first signal ends the run; the rest wait for the cleaning up)
            signal.signal(sig, signal.SIG_IGN)
        raise Interrupted(signum)

    saved = {sig: signal.signal(sig, on_signal) for sig in HANDLED}
    try:
        try:
            status = execute(plan, settings, secrets, live, step_runner, restore, out, held)
        except Interrupted as stop:
            interrupted = stop.signum
        except Exception as exc:
            step_runner.stop()
            with contextlib.suppress(Exception):
                print(f"rehearsal: internal error: {type(exc).__name__}", file=out, flush=True)
            status = EXIT_INTERNAL
    finally:
        gone = cleanup(step_runner, held.scratch)
        for sig, old in saved.items():
            signal.signal(sig, old)
    with contextlib.suppress(Exception):
        if held.scratch is not None and gone:
            print(
                "scratch directory removed: the copy, its -wal and -shm, its backup and the "
                "per-row digests are gone",
                file=out,
                flush=True,
            )
        elif held.scratch is not None:
            print(
                "the scratch directory could NOT be removed, and it holds a copy of the mail. "
                f"Remove it with: rm -rf -- {shlex.quote(str(held.scratch))}",
                file=out,
                flush=True,
            )
        if interrupted is not None:
            print(f"rehearsal: interrupted by signal {interrupted}", file=out, flush=True)
    if held.scratch is not None and not gone:
        return EXIT_NOT_REMOVED
    return 128 + interrupted if interrupted is not None else status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
