"""Weekly restore drill: prove, on a scratch copy, that the backups can actually be restored.

    python -m pyxops.drill        # what pyx-restore-drill.timer runs

A backup nobody has restored is a hope, not a backup. Each run:

1. restores the LATEST Litestream backup (snapshot + every later transaction) from the bucket with
   the owner's SSE-C key into a private temp directory, with Litestream's own full integrity check;
2. ``PRAGMA integrity_check`` on the restored file;
3. ``pyexchange-admin check-folders`` against the restored copy (the deployed code's own audit:
   every mailbox has its default folder set), via ``PYEXCHANGE_DATABASE_URL`` -- never the live
   database;
3b. ``pyexchange-admin check-blobs --deep`` against the restored copy: every
   blob's count, reference, size and length, and its bytes hashed again -- the backup proven at the
   level of message content, every week (:func:`blobs_verdict` says how its answer is read: a copy
   that has no blob store yet is "not yet migrated", a pass with a note);
4. compares the per-mailbox item counts with the live database (opened read-only), allowing the
   drift of mail that arrived in the seconds between the two reads;
5. downloads the newest config bundle, verifies every checksum, and untars it (the restore path of
   the secrets and unit files) -- and that it holds no ``ssec.key``;
6. deletes every temp copy (they hold mail), and records the verdict for the monitor.

Failure at any step is reported (ntfy, with step names and counts only) and exits 1; success is a
log line and a state record. The live database is only ever read.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import bundle as bundle_mod
from .common import (
    Completed,
    Redactor,
    Secrets,
    Settings,
    app_db_path,
    load_secrets,
    log,
    read_env_file,
    record_job,
    run,
    send_ntfy,
    utc_now,
)
from .retention import parse_bundle_key
from .s3 import BucketAPI, S3Error, make_bucket

#: allowed difference between live and restored item counts of one mailbox: mail that arrived or
#: was deleted between the two reads. A broken restore differs by far more.
DRIFT_ABSOLUTE = 5
DRIFT_RELATIVE = 0.05
BUNDLE_MAX_AGE_DAYS = 2


@dataclass
class Step:
    name: str
    ok: bool
    detail: str


@dataclass
class DrillReport:
    steps: list[Step] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str) -> bool:
        self.steps.append(Step(name, ok, detail))
        return ok

    @property
    def ok(self) -> bool:
        return bool(self.steps) and all(s.ok for s in self.steps)

    def summary(self) -> str:
        return "; ".join(f"{s.name}: {'ok' if s.ok else 'FAILED'} ({s.detail})" for s in self.steps)

    def failures(self) -> str:
        return "; ".join(f"{s.name}: {s.detail}" for s in self.steps if not s.ok)


# --------------------------------------------------------------------------- #
# pure-ish pieces (each unit-tested)
# --------------------------------------------------------------------------- #


def item_counts(db: Path) -> dict[int, int]:
    """``mailbox_id -> item count`` straight from a database file, opened read-only."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        counts = {int(m): 0 for (m,) in con.execute("SELECT id FROM mailbox")}
        for mailbox_id, n in con.execute(
            "SELECT mailbox_id, COUNT(*) FROM item GROUP BY mailbox_id"
        ):
            counts[int(mailbox_id)] = int(n)
        return counts
    finally:
        con.close()


def compare_counts(live: dict[int, int], restored: dict[int, int]) -> list[str]:
    """Problems between the live and restored per-mailbox counts (empty list = they agree).

    The mailbox sets must match exactly; each count may differ by up to
    ``max(5, 5 %)`` of the live count (mail arriving or being deleted while the drill runs)."""
    problems: list[str] = []
    if set(live) != set(restored):
        problems.append(f"mailboxes differ (live {sorted(live)}, restored {sorted(restored)})")
    for mid in sorted(set(live) & set(restored)):
        allowed = max(DRIFT_ABSOLUTE, int(live[mid] * DRIFT_RELATIVE))
        if abs(live[mid] - restored[mid]) > allowed:
            problems.append(
                f"mailbox {mid}: live has {live[mid]} items, the restore {restored[mid]} "
                f"(allowed drift {allowed})"
            )
    return problems


def integrity_check(db: Path) -> str:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        return str(con.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        con.close()


def newest_bundle_key(keys: list[str], prefix: str) -> tuple[str, date] | None:
    best: tuple[str, date] | None = None
    for key in keys:
        day = parse_bundle_key(key, prefix)
        if day is not None and (best is None or day > best[1]):
            best = (key, day)
    return best


def free_space_ok(path: Path, need_bytes: int) -> bool:
    return shutil.disk_usage(path).free >= need_bytes


# --------------------------------------------------------------------------- #
# the drill
# --------------------------------------------------------------------------- #

Runner = Callable[..., Completed]


def restore_latest(
    settings: Settings, secrets: Secrets, db_path: Path, out: Path, runner: Runner = run
) -> Completed:
    return runner(
        [
            settings.litestream_bin,
            "restore",
            "-config",
            str(settings.litestream_config),
            "-o",
            str(out),
            "-integrity-check",
            "full",
            str(db_path),
        ],
        timeout=1800,
        env=secrets.litestream_env(database=db_path),
    )


def _admin_env(restored: Path) -> dict[str, str]:
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(Path.home()),
        "PYEXCHANGE_DATABASE_URL": f"sqlite:///{restored}",
    }


def run_check_folders(settings: Settings, restored: Path, runner: Runner = run) -> Completed:
    admin = settings.app_dir / ".venv" / "bin" / "pyexchange-admin"
    return runner(
        [str(admin), "check-folders"], timeout=300, env=_admin_env(restored), cwd=settings.app_dir
    )


#: The deep audit reads every blob of the restored copy: seconds for the database of today, and
#: minutes if the mail grows a hundredfold.
CHECK_BLOBS_TIMEOUT = 1800


def run_check_blobs(settings: Settings, restored: Path, runner: Runner = run) -> Completed:
    """``pyexchange-admin check-blobs --deep`` on the restored copy (read-only: the command opens
    the file with a read-only engine, and the copy is the drill's own scratch file)."""
    admin = settings.app_dir / ".venv" / "bin" / "pyexchange-admin"
    return runner(
        [str(admin), "check-blobs", "--deep"],
        timeout=CHECK_BLOBS_TIMEOUT,
        env=_admin_env(restored),
        cwd=settings.app_dir,
    )


def blobs_verdict(proc: Completed) -> tuple[bool, str]:
    """How the answer of ``check-blobs --deep`` on a restored copy is read: ``(passed, detail)``.

    Exit 0 passes, and says how much it audited. Exit 1 fails, naming the violations (codes, counts
    and ids; the command prints no byte of a message) -- except when the only violation is
    ``schema_missing``: the backup was taken before the blob store's migration ran, which is the
    state of every backup until that deploy, and a pass with a note. So is an installed release
    that has no ``check-blobs`` command yet (the drill's tooling is installed apart from the
    checkout, and may be ahead of it). Anything else fails.
    """
    lines = proc.stdout.strip().splitlines()
    violations = [ln for ln in lines if ln.startswith("VIOLATION ")]
    if proc.ok:
        facts = [ln for ln in lines if ln.startswith(("blob store:", "deep:"))]
        return True, "; ".join(facts)[:200] or "ok"
    codes = {ln.split()[1] for ln in violations if len(ln.split()) > 1}
    if proc.returncode == 1 and codes == {"schema_missing"}:
        return True, "not yet migrated: the restored copy has no blob store (schema_missing)"
    if proc.returncode == 2 and "check-blobs" in proc.stderr and "invalid choice" in proc.stderr:
        return True, "not yet deployed: the installed release has no check-blobs command"
    if violations:
        return False, "; ".join(violations)[:200]
    return False, f"exit {proc.returncode}: {(proc.stdout + proc.stderr).strip()[-200:]}"


def run_drill(
    settings: Settings,
    secrets: Secrets,
    bucket: BucketAPI | None,
    *,
    runner: Runner = run,
    now: Callable[[], float] | None = None,
) -> DrillReport:
    report = DrillReport()
    db = app_db_path(settings)
    if db is None or not db.exists():
        report.add("live database", False, "cannot find the live database file")
        return report
    if not settings.drill_tmp.exists():  # made here (Docker: in the volume): only this uid's
        settings.drill_tmp.mkdir(parents=True, mode=0o700)
    work = Path(tempfile.mkdtemp(prefix="pyx-drill-", dir=settings.drill_tmp))
    work.chmod(0o700)
    try:
        need = db.stat().st_size * 4 + 64 * 1024 * 1024
        if not report.add(
            "free space",
            free_space_ok(work, need),
            f"need about {need // 2**20} MiB in {settings.drill_tmp}",
        ):
            return report
        _database_steps(settings, secrets, db, work, report, runner)
        if bucket is not None:  # a Docker install has no config bundle and no S3 client
            _encryption_step(settings, bucket, report)
            _bundle_steps(settings, bucket, work, report, now)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        report.add("temp copies deleted", not work.exists(), "restored database and bundle removed")
    return report


def _database_steps(
    settings: Settings,
    secrets: Secrets,
    live: Path,
    work: Path,
    report: DrillReport,
    runner: Runner,
) -> None:
    restored = work / "restored.db"
    proc = restore_latest(settings, secrets, live, restored, runner)
    restored_ok = proc.ok and restored.is_file()
    if restored_ok:
        detail = f"litestream restore exit 0, {restored.stat().st_size // 1024} KiB"
    else:
        tail = (proc.stderr or proc.stdout).strip()[-200:]
        detail = f"litestream restore exit {proc.returncode}: {tail}"
    if not report.add("restore latest", restored_ok, detail):
        return
    try:
        verdict = integrity_check(restored)
    except sqlite3.Error as exc:
        verdict = f"unreadable ({type(exc).__name__})"
    report.add("integrity_check", verdict == "ok", verdict)
    cf = run_check_folders(settings, restored, runner)
    report.add(
        "check-folders",
        cf.ok,
        (cf.stdout.strip().splitlines() or ["(no output)"])[-1][:200]
        if cf.ok
        else f"exit {cf.returncode}: {(cf.stdout + cf.stderr).strip()[-200:]}",
    )
    blobs_ok, blobs_detail = blobs_verdict(run_check_blobs(settings, restored, runner))
    report.add("check-blobs", blobs_ok, blobs_detail)
    try:
        problems = compare_counts(item_counts(live), item_counts(restored))
    except sqlite3.Error as exc:
        problems = [f"cannot compare ({type(exc).__name__})"]
    report.add("item counts vs live", not problems, "; ".join(problems) or "all mailboxes agree")


def _encryption_step(settings: Settings, bucket: BucketAPI, report: DrillReport) -> None:
    """A Litestream object and the newest config bundle must be unreadable without the key."""
    probes: list[str] = []
    try:
        probes.extend(o.key for o in bucket.list(f"{settings.s3_prefix.strip('/')}/db/", limit=1))
        probes.extend(o.key for o in bucket.list(settings.config_prefix, limit=1))
    except S3Error as exc:
        report.add("encrypted at rest", False, str(exc))
        return
    if not probes:
        report.add("encrypted at rest", False, "no objects found to probe")
        return
    clear = [k.rsplit("/", 1)[-1] for k in probes if bucket.readable_without_key(k)]
    report.add(
        "encrypted at rest",
        not clear,
        f"readable WITHOUT the key: {', '.join(clear)}"
        if clear
        else f"{len(probes)} objects refuse a keyless read",
    )


def _bundle_steps(
    settings: Settings,
    bucket: BucketAPI,
    work: Path,
    report: DrillReport,
    now: Callable[[], float] | None,
) -> None:
    try:
        listing = bucket.list(settings.config_prefix)
    except S3Error as exc:
        report.add("config bundle", False, str(exc))
        return
    newest = newest_bundle_key([o.key for o in listing], settings.config_prefix)
    if newest is None:
        report.add("config bundle", False, f"no bundle under {settings.config_prefix}")
        return
    key, day = newest
    today = utc_now().date() if now is None else date.fromtimestamp(now())
    age = (today - day).days
    if not report.add(
        "config bundle age",
        age <= BUNDLE_MAX_AGE_DAYS,
        f"newest is {key.rsplit('/', 1)[-1]} ({age} d old)",
    ):
        return
    dest = work / "bundle.tar.gz"
    try:
        size = bucket.get_file(key, dest)
        head = bucket.head(key) or {}
    except S3Error as exc:
        report.add("config bundle download", False, str(exc))
        return
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    want = (head.get("Metadata") or {}).get("sha256")
    record = "matches the upload record" if want == digest else "has no upload record"
    report.add(
        "config bundle checksum", want is None or want == digest, f"{size} bytes, sha256 {record}"
    )
    problems = bundle_mod.verify_bundle(dest)
    report.add(
        "config bundle contents",
        not problems,
        "; ".join(problems) or "manifest, required files and dkim key present, no ssec.key",
    )
    if problems:
        return
    extract_dir = work / "extracted"
    extract_dir.mkdir()
    try:
        files = bundle_mod.extract_bundle(dest, extract_dir)
    except Exception as exc:
        report.add("config bundle untar", False, f"{type(exc).__name__}")
        return
    env_file = extract_dir / bundle_mod.ARC_ETC / "pyexchange.env"
    sane = bool(read_env_file(env_file).get("PYEXCHANGE_DATABASE_URL"))
    report.add(
        "config bundle untar",
        sane,
        f"{len(files)} files extracted; env file {'readable' if sane else 'EMPTY'}",
    )


def main(argv: list[str] | None = None) -> int:
    settings = Settings.from_env()
    secrets = load_secrets(settings)
    redact = Redactor(secrets.values())
    try:
        report = run_drill(settings, secrets, None if settings.docker else make_bucket(secrets))
    except Exception as exc:
        report = DrillReport()
        report.add("drill", False, redact(f"{type(exc).__name__}: {exc}"))
    detail = redact(report.summary())
    if report.ok:
        log(f"restore drill ok: {detail}", redact=redact)
        record_job(settings, "last_restore_drill", ok=True, detail=detail)
        return 0
    log(f"restore drill FAILED: {detail}", redact=redact)
    record_job(settings, "last_restore_drill", ok=False, detail=detail)
    send_ntfy(
        secrets.ntfy_url,
        "[pyx] RESTORE DRILL FAILED",
        redact(report.failures())[:600],
        priority="high",
        tags="rotating_light",
        redact=redact,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
