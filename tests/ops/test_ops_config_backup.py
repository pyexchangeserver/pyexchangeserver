"""The nightly config backup: upload, verification of the upload, pruning, failure handling."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from pyxops import bundle, config_backup
from pyxops.common import Settings, read_json
from pyxops.retention import parse_bundle_key
from pyxops.s3 import S3Error

from .helpers import FakeBucket


def old_bundle_keys(box: Settings, days: list[date]) -> list[str]:
    return [f"{box.config_prefix}{d.isoformat()}.tar.gz" for d in days]


def test_upload_lands_under_the_config_prefix_with_a_checksum(box: Settings) -> None:
    bucket = FakeBucket()
    out = config_backup.run_backup(box, bucket, today=date(2026, 10, 16))
    assert out.key == "pyexchange/config/2026-10-16.tar.gz"
    data, meta = bucket.objects[out.key]
    assert len(data) == out.size
    assert len(meta["sha256"]) == 64
    assert out.pruned == 0 and out.kept == 1


def test_the_nightly_job_passes_the_key_so_a_stray_copy_fails_the_backup(box: Settings) -> None:
    (box.etc_dir / "notes.txt").write_text(
        "the key is QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU=\n", encoding="utf-8"
    )
    bucket = FakeBucket()
    with pytest.raises(bundle.BundleError, match="encryption key"):
        config_backup.run_backup(
            box,
            bucket,
            today=date(2026, 10, 16),
            forbidden=("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU=",),
        )
    assert bucket.objects == {}


def test_the_prefix_is_configurable_so_tests_never_touch_the_real_one(box: Settings) -> None:
    test_box = replace(box, s3_prefix="_ops1-test/x")
    bucket = FakeBucket()
    out = config_backup.run_backup(test_box, bucket, today=date(2026, 10, 16))
    assert out.key.startswith("_ops1-test/x/config/")
    assert all(k.startswith("_ops1-test/x/") for k in bucket.objects)


def test_pruning_keeps_30_daily_and_the_monthly_firsts(box: Settings) -> None:
    bucket = FakeBucket()
    today = date(2026, 10, 16)
    old = [today - timedelta(days=n) for n in range(1, 120)]
    for key in old_bundle_keys(box, old):
        bucket.objects[key] = (b"old", {})
    unrelated = "pyexchange/db/ltx/9/0000000000000001-0000000000000001.ltx"
    bucket.objects[unrelated] = (b"litestream", {})
    out = config_backup.run_backup(box, bucket, today=today)
    kept = {parse_bundle_key(k, box.config_prefix) for k in bucket.objects} - {None}
    assert out.key in bucket.objects
    assert unrelated in bucket.objects  # retention only ever touches config bundles
    assert unrelated not in bucket.deleted
    assert len(kept) == out.kept
    newest30 = {today - timedelta(days=n) for n in range(30)}
    assert newest30 <= kept
    assert date(2026, 7, 1) in kept and date(2026, 8, 1) in kept and date(2026, 9, 1) in kept
    assert out.pruned == len(bucket.deleted) > 0


def test_a_failed_upload_prunes_nothing(box: Settings) -> None:
    bucket = FakeBucket()
    old = [date(2026, 6, 1) + timedelta(days=n) for n in range(60)]
    for key in old_bundle_keys(box, old):
        bucket.objects[key] = (b"old", {})
    bucket.fail_put = True
    with pytest.raises(S3Error):
        config_backup.run_backup(box, bucket, today=date(2026, 10, 16))
    assert bucket.deleted == []


def test_an_upload_that_does_not_verify_prunes_nothing(box: Settings) -> None:
    bucket = FakeBucket()
    old = [date(2026, 6, 1) + timedelta(days=n) for n in range(60)]
    for key in old_bundle_keys(box, old):
        bucket.objects[key] = (b"old", {})
    bucket.corrupt_after_put = True  # the object stored differs from what was sent
    with pytest.raises(S3Error, match="mismatch"):
        config_backup.run_backup(box, bucket, today=date(2026, 10, 16))
    assert bucket.deleted == []


def test_same_day_rerun_overwrites_instead_of_piling_up(box: Settings) -> None:
    bucket = FakeBucket()
    config_backup.run_backup(box, bucket, today=date(2026, 10, 16))
    config_backup.run_backup(box, bucket, today=date(2026, 10, 16))
    assert len([k for k in bucket.objects if k.endswith(".tar.gz")]) == 1


def test_main_records_a_failure_and_alerts_without_leaking_secrets(
    box: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in (
        "etc_dir",
        "backup_dir",
        "state_dir",
        "bundle_extra_files",
        "systemd_dir",
        "app_env_file",
    ):
        monkeypatch.setenv(f"PYX_OPS_{name.upper()}", str(getattr(box, name)))
    sent: list[tuple[str, str, str]] = []

    def fake_send(url: str, title: str, message: str, **kw: object) -> bool:
        sent.append((url, title, message))
        return True

    class Boom:
        def __getattr__(self, name: str) -> object:
            raise S3Error("put pyexchange/config/x: ClientError AccessDenied")

    monkeypatch.setattr(config_backup, "send_ntfy", fake_send)
    monkeypatch.setattr(config_backup, "make_bucket", lambda secrets: Boom())
    assert config_backup.main([]) == 1
    record = read_json(box.state_dir / "last_config_backup.json")
    assert record["ok"] is False and record["last_success"] is None
    assert len(sent) == 1
    _url, title, message = sent[0]
    assert "FAILED" in title and "AccessDenied" in message
    everything = capsys.readouterr().out + title + message
    for secret in (
        "AKIATESTACCESSKEY123",
        "test-secret-access-key-abcdef",
        "very-secret-topic-xyz",
    ):
        assert secret not in everything


def test_main_success_records_last_success(box: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "etc_dir",
        "backup_dir",
        "state_dir",
        "bundle_extra_files",
        "systemd_dir",
        "app_env_file",
    ):
        monkeypatch.setenv(f"PYX_OPS_{name.upper()}", str(getattr(box, name)))
    bucket = FakeBucket()
    monkeypatch.setattr(config_backup, "make_bucket", lambda secrets: bucket)
    monkeypatch.setattr(
        config_backup, "docker_redis_dump", lambda settings: (None, "not included: test")
    )
    assert config_backup.main([]) == 0
    record = read_json(box.state_dir / "last_config_backup.json")
    assert record["ok"] is True and record["last_success"]
    assert any(k.endswith(".tar.gz") for k in bucket.objects)
    # the state file is private
    assert (box.state_dir / "last_config_backup.json").stat().st_mode & 0o777 == 0o600


def test_redis_dump_helper_tolerates_a_missing_container(box: Settings) -> None:
    settings = replace(box, docker_bin="/nonexistent/docker")
    blob, note = config_backup.docker_redis_dump(settings)
    assert blob is None and note.startswith("not included")


def test_redis_dump_helper_copies_the_rdb(box: Settings, tmp_path: Path) -> None:
    """A fake `docker` that answers exec SAVE and cp: proves the command shapes."""
    fake = tmp_path / "docker"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = exec ]; then echo OK; exit 0; fi\n'
        'if [ "$1" = cp ]; then printf RDBDATA > "$3"; exit 0; fi\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    settings = replace(box, docker_bin=str(fake))
    blob, note = config_backup.docker_redis_dump(settings)
    assert blob == b"RDBDATA" and note == "included"
