"""Nightly config/secrets bundle -> ``<prefix>/config/YYYY-MM-DD.tar.gz`` (SSE-C), 30 daily + 12
monthly. Run by ``pyx-config-backup.timer``: ``python -m pyxops.config_backup``.

Order matters: build, upload, VERIFY the upload (size + sha256 metadata), and only then prune old
bundles -- a failed or unverified upload never costs an older restore point. On any failure: record
it, alert on ntfy (immediately; the monitor separately flags a bundle gone stale), exit 1."""

from __future__ import annotations

import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import bundle as bundle_mod
from .common import (
    Redactor,
    Settings,
    load_secrets,
    log,
    record_job,
    run,
    send_ntfy,
    utc_now,
)
from .retention import plan_retention
from .s3 import BucketAPI, S3Error, make_bucket

MAX_REDIS_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class BackupOutcome:
    key: str
    size: int
    files: int
    redis: str
    pruned: int
    kept: int


def docker_redis_dump(settings: Settings) -> tuple[bytes | None, str]:
    """The rspamd Redis (Bayes statistics) as an RDB file: ``SAVE`` (a few ms for this dataset),
    then ``docker cp`` of ``/data/dump.rdb``. Best effort -- the bundle is still worth having
    without it, so every failure is a note, not an error."""
    name = settings.redis_container
    saved = run([settings.docker_bin, "exec", name, "redis-cli", "SAVE"], timeout=60)
    ok = saved.ok and "OK" in saved.stdout
    with tempfile.TemporaryDirectory(prefix="pyx-redis-") as tmp:
        dest = Path(tmp) / "dump.rdb"
        copied = run([settings.docker_bin, "cp", f"{name}:/data/dump.rdb", str(dest)], timeout=60)
        if not copied.ok or not dest.is_file():
            return None, "not included: could not copy dump.rdb from the container"
        if dest.stat().st_size > MAX_REDIS_BYTES:
            return None, "not included: dump.rdb is larger than 64 MiB"
        data = dest.read_bytes()
    return data, "included" if ok else "stale (SAVE failed; copied the last periodic dump)"


def run_backup(
    settings: Settings,
    bucket: BucketAPI,
    *,
    today: date | None = None,
    fetch_redis: Callable[[], tuple[bytes | None, str]] | None = None,
    forbidden: tuple[str, ...] = (),
) -> BackupOutcome:
    day = today or utc_now().date()
    key = f"{settings.config_prefix}{day.isoformat()}.tar.gz"
    with tempfile.TemporaryDirectory(prefix="pyx-config-") as tmp:
        built = bundle_mod.build_bundle(
            settings, Path(tmp) / f"{day.isoformat()}.tar.gz", fetch_redis, forbidden=forbidden
        )
        bucket.put_file(key, built.path, {"sha256": built.sha256, "files": str(built.files)})
        head = bucket.head(key)
        if head is None:
            raise S3Error(f"upload not visible afterwards: {key}")
        if int(head.get("ContentLength", -1)) != built.size:
            raise S3Error(f"uploaded size mismatch for {key}")
        if (head.get("Metadata") or {}).get("sha256") != built.sha256:
            raise S3Error(f"uploaded checksum metadata mismatch for {key}")
    plan = plan_retention(
        (o.key for o in bucket.list(settings.config_prefix)), settings.config_prefix
    )
    if key not in plan.keep:  # cannot happen (newest is always kept) -- never prune on a surprise
        raise S3Error("retention plan would drop the bundle just uploaded; pruning skipped")
    for old in plan.delete:
        bucket.delete(old)
    return BackupOutcome(
        key, built.size, built.files, built.redis, len(plan.delete), len(plan.keep)
    )


def main(argv: list[str] | None = None) -> int:
    settings = Settings.from_env()
    secrets = load_secrets(settings)
    redact = Redactor(secrets.values())
    try:
        bucket = make_bucket(secrets)
        out = run_backup(
            settings,
            bucket,
            fetch_redis=lambda: docker_redis_dump(settings),
            forbidden=(secrets.ssec_key_b64,),
        )
    except Exception as exc:  # the job's contract: any failure is recorded and alerted
        detail = redact(f"{type(exc).__name__}: {exc}")
        log(f"config backup FAILED: {detail}", redact=redact)
        record_job(settings, "last_config_backup", ok=False, detail=detail)
        send_ntfy(
            secrets.ntfy_url,
            "[pyx] config backup FAILED",
            f"Nightly config bundle failed: {detail[:200]}",
            priority="high",
            tags="warning",
            redact=redact,
        )
        return 1
    detail = (
        f"{out.key}: {out.size} bytes, {out.files} files, redis {out.redis}; "
        f"kept {out.kept}, pruned {out.pruned}"
    )
    log(f"config backup ok: {detail}", redact=redact)
    record_job(settings, "last_config_backup", ok=True, detail=detail)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
