"""OPT-IN integration tests against the REAL backup bucket (never the production prefix).

    PYX_OPS_INTEGRATION=1 PYX_LITESTREAM_BIN=/path/to/litestream \\
        uv run --with boto3 pytest tests/ops/test_ops_integration_bucket.py -q

Needs root-readable ``/etc/pyexchangeserver/backup/{s3.env,ssec.key}`` (or ``PYX_OPS_BACKUP_DIR``),
``boto3`` importable and a Litestream 0.5.x binary. Everything is written under
``_ops1-test/<random>/`` and deleted afterwards; the production prefix ``pyexchange/`` is never
touched (the fixture refuses to run if the prefix does not start with ``_ops1-test/``). Skipped
unless ``PYX_OPS_INTEGRATION=1``, so the default gate needs no network.
"""

from __future__ import annotations

import base64
import importlib.util
import os
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from pyxops import bundle, config_backup, drill
from pyxops.common import Secrets, Settings, load_secrets
from pyxops.s3 import Bucket, S3Error, make_bucket

from .test_ops_drill import add_items, make_db

pytestmark = pytest.mark.ops_integration

REAL_BACKUP_DIR = Path(os.environ.get("PYX_OPS_BACKUP_DIR", "/etc/pyexchangeserver/backup"))


@pytest.fixture(scope="module", autouse=True)
def _enabled() -> None:
    if os.environ.get("PYX_OPS_INTEGRATION") != "1":
        pytest.skip("set PYX_OPS_INTEGRATION=1 to talk to the real bucket (under _ops1-test/ only)")
    if importlib.util.find_spec("boto3") is None:
        pytest.skip("boto3 is not importable (use: uv run --with boto3 pytest ...)")
    if not (REAL_BACKUP_DIR / "s3.env").is_file() or not (REAL_BACKUP_DIR / "ssec.key").is_file():
        pytest.skip(f"no credentials under {REAL_BACKUP_DIR}")


@pytest.fixture
def real(box: Settings) -> Iterator[tuple[Settings, Secrets, Bucket, str]]:
    prefix = f"_ops1-test/it-{uuid.uuid4().hex[:12]}"
    assert prefix.startswith("_ops1-test/")
    settings = replace(box, backup_dir=REAL_BACKUP_DIR, s3_prefix=prefix)
    # the real backup directory also holds the live ntfy topic and Healthchecks URL: never use them
    secrets = replace(load_secrets(settings), ntfy_url="", healthcheck_url="")
    bucket = make_bucket(secrets)
    try:
        yield settings, secrets, bucket, prefix
    finally:
        for obj in bucket.list(prefix + "/"):
            assert obj.key.startswith("_ops1-test/")
            bucket.delete(obj.key)


def wrong_key_bucket(secrets: Secrets) -> Bucket:
    other = replace(secrets, ssec_key_b64=base64.b64encode(os.urandom(32)).decode())
    return make_bucket(other)


def test_config_bundle_roundtrip_retention_and_encryption(real) -> None:  # noqa: ANN001
    settings, secrets, bucket, prefix = real
    today = datetime.now(UTC).date()
    # 38 older "daily" bundles (tiny placeholders) so pruning has real work to do
    tiny = Path(settings.state_dir.parent / "tiny.bin")
    tiny.parent.mkdir(parents=True, exist_ok=True)
    tiny.write_bytes(b"placeholder")
    for n in range(1, 39):
        bucket.put_file(f"{settings.config_prefix}{today - timedelta(days=n)}.tar.gz", tiny)
    out = config_backup.run_backup(
        settings, bucket, today=today, fetch_redis=lambda: (b"RDB", "included")
    )
    assert out.key == f"{prefix}/config/{today}.tar.gz"
    assert out.pruned >= 8  # 39 bundles -> 30 daily (+ the monthly firsts)
    remaining = {o.key for o in bucket.list(settings.config_prefix)}
    assert out.key in remaining
    assert len(remaining) == out.kept <= 42

    # downloaded again with the key: a valid bundle with no ssec.key
    dest = settings.state_dir.parent / "dl.tar.gz"
    bucket.get_file(out.key, dest)
    assert bundle.verify_bundle(dest) == []
    head = bucket.head(out.key)
    assert (
        head is not None and head["ServerSideEncryption" if False else "ContentLength"] == out.size
    )

    # encrypted at rest: not readable without the key, not readable with another key
    assert bucket.readable_without_key(out.key) is False
    with pytest.raises(S3Error):
        wrong_key_bucket(secrets).get_file(out.key, settings.state_dir.parent / "nope.bin")

    # the drill's bundle steps against the real object
    report = drill.DrillReport()
    work = settings.state_dir.parent / "drillwork"
    work.mkdir()
    drill._bundle_steps(settings, bucket, work, report, None)
    drill._encryption_step(settings, bucket, report)
    assert report.ok, report.summary()


def test_litestream_replicates_encrypted_and_the_drill_restores_it(
    real, litestream_bin: str
) -> None:  # noqa: ANN001
    settings, secrets, bucket, prefix = real
    tmp = settings.state_dir.parent
    live = tmp / "live.db"
    make_db(live, {"a@x.test": 30, "b@x.test": 11})
    settings.app_env_file.write_text(
        f"PYEXCHANGE_DATABASE_URL=sqlite:///{live}\n", encoding="utf-8"
    )
    text = (Path(__file__).resolve().parents[2] / "deployment/ops/litestream.yml").read_text(
        encoding="utf-8"
    )
    for src, dst in (
        ("/var/lib/pyexchange/pyexchange.db", str(live)),
        ("/var/lib/litestream/pyexchange", str(tmp / "meta")),
        ("/etc/pyexchangeserver/backup/ssec.key", str(REAL_BACKUP_DIR / "ssec.key")),
        ("/run/litestream.sock", str(tmp / "ls.sock")),
        ("path: pyexchange/db", f"path: {prefix}/db"),
    ):
        assert src in text, src
        text = text.replace(src, dst)
    settings.litestream_config.write_text(text, encoding="utf-8")
    settings = replace(settings, litestream_bin=litestream_bin)
    env = secrets.litestream_env()

    done = subprocess.run(
        [litestream_bin, "replicate", "-once", "-config", str(settings.litestream_config)],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )
    assert done.returncode == 0, done.stderr[-300:]
    objs = bucket.list(f"{prefix}/db/")
    assert objs, "nothing was replicated"
    # ENCRYPTION PROOF: the template's sse-customer-* settings really took effect
    assert all(not bucket.readable_without_key(o.key) for o in objs), (
        "a replicated object is readable without the key"
    )

    # a restore with the WRONG key fails
    wrong = tmp / "wrong.key"
    wrong.write_text(base64.b64encode(os.urandom(32)).decode() + "\n", encoding="utf-8")
    bad_cfg = tmp / "bad.yml"
    bad_cfg.write_text(
        text.replace(str(REAL_BACKUP_DIR / "ssec.key"), str(wrong)), encoding="utf-8"
    )
    bad = subprocess.run(
        [litestream_bin, "restore", "-config", str(bad_cfg), "-o", str(tmp / "bad.db"), str(live)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert bad.returncode != 0 and not (tmp / "bad.db").exists()

    # the live database moves on a little; then the full drill: real restore, check-folders, bundle
    add_items(live, {"a@x.test": 1})
    out = config_backup.run_backup(
        settings, bucket, today=date.today(), fetch_redis=lambda: (None, "not included: test")
    )
    report = drill.run_drill(settings, secrets, bucket)
    assert report.ok, report.summary()
    names = [s.name for s in report.steps]
    assert (
        "restore latest" in names
        and "encrypted at rest" in names
        and "config bundle untar" in names
    )
    assert out.key
