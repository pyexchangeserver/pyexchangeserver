"""The weekly restore drill: its comparison logic, its orchestration (every failure path, and that
scratch copies are always removed), and real runs against a Litestream ``file`` replica."""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from pyxops import bundle, drill
from pyxops.common import Completed, Secrets, Settings, load_secrets, read_json
from pyxops.common import run as run_for_real

from .helpers import FakeBucket

# --------------------------------------------------------------------------- #
# a live database with the real schema
# --------------------------------------------------------------------------- #


def make_db(path: Path, items: dict[str, int]) -> None:
    """A database with the real schema: one user + mailbox + default folders per address and
    `items[address]` rows in its Inbox."""

    from pyexchangeserver.store import (
        create_db_engine,
        create_session_factory,
        create_user,
        init_schema,
        session_scope,
    )

    engine = create_db_engine(f"sqlite:///{path}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as s:
        for address in items:
            create_user(s, address, "pw-for-tests")
    add_items(path, items)
    engine.dispose()


def add_items(path: Path, items: dict[str, int]) -> None:
    from sqlalchemy import select

    from pyexchangeserver.store import (
        Folder,
        Item,
        User,
        create_db_engine,
        create_session_factory,
        session_scope,
    )

    engine = create_db_engine(f"sqlite:///{path}")
    factory = create_session_factory(engine)
    with session_scope(factory) as s:
        for address, n in items.items():
            user = s.scalar(select(User).where(User.primary_address == address))
            assert user is not None and user.mailbox is not None
            mb = user.mailbox
            folder = s.scalar(
                select(Folder).where(Folder.mailbox_id == mb.id, Folder.special_role == "inbox")
            )
            assert folder is not None
            for _ in range(n):
                mid, cn = mb.next_object_id, mb.next_change_number
                mb.next_object_id, mb.next_change_number = mid + 1, cn + 1
                s.add(
                    Item(
                        mailbox_id=mb.id,
                        folder_id=folder.id,
                        mid=mid,
                        added_to_folder_cn=cn,
                        change_number=cn,
                        subject="s",
                    )
                )
    engine.dispose()


def copy_db(src: Path, dst: Path) -> None:
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    d = sqlite3.connect(dst)
    s.backup(d)
    d.close()
    s.close()


# --------------------------------------------------------------------------- #
# pure comparison helpers
# --------------------------------------------------------------------------- #


def test_compare_counts_allows_small_drift_only() -> None:
    assert drill.compare_counts({1: 100, 2: 3}, {1: 100, 2: 3}) == []
    assert drill.compare_counts({1: 100}, {1: 103}) == []  # within max(5, 5%)
    assert drill.compare_counts({1: 1000}, {1: 1049}) == []  # 5% of 1000 = 50
    assert drill.compare_counts({1: 1000}, {1: 1051}) != []
    assert drill.compare_counts({1: 100}, {1: 0}) != []  # an empty restore of a full mailbox
    assert drill.compare_counts({1: 2}, {1: 8}) != []  # tiny mailbox, drift 6 > 5


def test_compare_counts_requires_the_same_mailboxes() -> None:
    problems = drill.compare_counts({1: 5, 2: 5}, {1: 5})
    assert problems and "mailboxes differ" in problems[0]
    assert drill.compare_counts({1: 5}, {1: 5, 9: 0}) != []


def test_newest_bundle_key_picks_by_date_not_lexical_noise() -> None:
    prefix = "pyexchange/config/"
    keys = [
        f"{prefix}2026-09-30.tar.gz",
        f"{prefix}2026-10-02.tar.gz",
        f"{prefix}2026-10-01.tar.gz",
        f"{prefix}junk.txt",
        "other/2027-01-01.tar.gz",
    ]
    assert drill.newest_bundle_key(keys, prefix) == (
        f"{prefix}2026-10-02.tar.gz",
        date(2026, 10, 2),
    )
    assert drill.newest_bundle_key([], prefix) is None


def test_item_counts_reads_a_database_read_only(tmp_path: Path) -> None:
    db = tmp_path / "d.db"
    make_db(db, {"a@x.test": 7, "b@x.test": 0})
    before = db.read_bytes()
    counts = drill.item_counts(db)
    assert sorted(counts.values()) == [0, 7]
    assert db.read_bytes() == before


# --------------------------------------------------------------------------- #
# orchestration with a fake `litestream restore` (a backup-API copy of the live file)
# --------------------------------------------------------------------------- #


class Rig:
    def __init__(self, box: Settings, tmp_path: Path) -> None:
        self.box = box
        self.live = tmp_path / "live.db"
        make_db(self.live, {"a@x.test": 30, "b@x.test": 12})
        self.bucket = FakeBucket()
        self.today = date(2026, 10, 16)
        self.add_bundle(self.today)
        self.restore_calls: list[list[str]] = []
        self.restore_mutator: Callable[[Path], None] = lambda p: None
        self.check_folders_rc = 0
        self.restore_rc = 0
        #: What the fake ``check-blobs --deep`` answers (exit code, stdout, stderr); with
        #: ``real_check_blobs`` the drill runs the real command of this checkout instead.
        self.check_blobs: tuple[int, str, str] = (
            0,
            "blob store: 0 blobs, 0 bytes; rows that refer to a blob: item 0\n"
            "deep: 0 blobs hashed again\nok: every count, reference, size and length agrees\n",
            "",
        )
        self.real_check_blobs = False
        self.commands: list[list[str]] = []

    def add_bundle(self, day: date) -> None:
        out = self.box.state_dir.parent / f"{day}.tar.gz"
        bundle.build_bundle(self.box, out)
        self.bucket.objects[f"{self.box.config_prefix}{day}.tar.gz"] = (
            out.read_bytes(),
            {"sha256": __import__("hashlib").sha256(out.read_bytes()).hexdigest()},
        )

    def runner(self, cmd: list[str], **kw: Any) -> Completed:
        if cmd[1] == "restore":
            self.restore_calls.append(cmd)
            out = Path(cmd[cmd.index("-o") + 1])
            if self.restore_rc == 0:
                copy_db(self.live, out)
                self.restore_mutator(out)
            return Completed(self.restore_rc, "", "restore failed" if self.restore_rc else "")
        if cmd[0].endswith("pyexchange-admin"):
            env = kw["env"]
            assert env["PYEXCHANGE_DATABASE_URL"].endswith("restored.db")
            assert str(self.live) not in env["PYEXCHANGE_DATABASE_URL"]
            self.commands.append(cmd[1:])
            if cmd[1] == "check-blobs":
                if self.real_check_blobs:
                    return run_for_real(cmd, **kw)
                return Completed(*self.check_blobs)
            return Completed(self.check_folders_rc, "every mailbox has its default folders\n", "")
        raise AssertionError(f"unexpected command {cmd}")

    def run(self) -> drill.DrillReport:
        import time

        fixed = time.mktime(self.today.timetuple()) + 43200
        return drill.run_drill(
            self.box, load_secrets(self.box), self.bucket, runner=self.runner, now=lambda: fixed
        )


@pytest.fixture
def rig(box: Settings, tmp_path: Path) -> Rig:
    box.state_dir.parent.mkdir(parents=True, exist_ok=True)
    # the drill's DB path comes from the env file
    box.app_env_file.write_text(
        f"PYEXCHANGE_DATABASE_URL=sqlite:///{tmp_path / 'live.db'}\n", encoding="utf-8"
    )
    return Rig(box, tmp_path)


def step(report: drill.DrillReport, name: str) -> drill.Step:
    return next(s for s in report.steps if s.name == name)


def scratch_dirs(box: Settings) -> list[Path]:
    return list(box.drill_tmp.glob("pyx-drill-*")) if box.drill_tmp.exists() else []


def test_drill_passes_when_everything_agrees(rig: Rig) -> None:
    live_before = rig.live.read_bytes()
    report = rig.run()
    assert report.ok, report.summary()
    names = [s.name for s in report.steps]
    for expected in (
        "restore latest",
        "integrity_check",
        "check-folders",
        "check-blobs",
        "item counts vs live",
        "config bundle checksum",
        "config bundle contents",
        "config bundle untar",
        "temp copies deleted",
    ):
        assert expected in names
    assert scratch_dirs(rig.box) == []
    # the restore was asked for the right thing: latest, full integrity check, from the config
    cmd = rig.restore_calls[0]
    assert cmd[0] == rig.box.litestream_bin and "-integrity-check" in cmd and "full" in cmd
    assert "-timestamp" not in cmd and "-txid" not in cmd
    assert cmd[cmd.index("-config") + 1] == str(rig.box.litestream_config)
    # the live database was never written
    assert rig.live.read_bytes() == live_before


def test_drill_tolerates_mail_that_arrived_meanwhile(rig: Rig) -> None:
    def newer_live(restored: Path) -> None:
        add_items(rig.live, {"a@x.test": 2})  # live moves on after the restore point

    rig.restore_mutator = newer_live
    assert rig.run().ok


def test_drill_fails_when_the_restore_is_missing_mail(rig: Rig) -> None:
    def lossy(restored: Path) -> None:
        con = sqlite3.connect(restored)
        con.execute("DELETE FROM item WHERE id IN (SELECT id FROM item LIMIT 20)")
        con.commit()
        con.close()

    rig.restore_mutator = lossy
    report = rig.run()
    assert not report.ok
    assert not step(report, "item counts vs live").ok
    assert "live has" in step(report, "item counts vs live").detail
    assert scratch_dirs(rig.box) == []


def test_drill_fails_on_a_corrupt_restore(rig: Rig) -> None:
    def corrupt(restored: Path) -> None:
        data = bytearray(restored.read_bytes())
        for off in range(4096 * 3, 4096 * 3 + 200):
            data[off] = 0xFF
        restored.write_bytes(bytes(data))

    rig.restore_mutator = corrupt
    report = rig.run()
    assert not report.ok
    assert not step(report, "integrity_check").ok
    assert scratch_dirs(rig.box) == []


def test_drill_fails_when_litestream_cannot_restore(rig: Rig) -> None:
    rig.restore_rc = 1
    report = rig.run()
    assert not report.ok and step(report, "restore latest").detail.startswith(
        "litestream restore exit 1"
    )
    assert "integrity_check" not in [
        s.name for s in report.steps
    ]  # nothing further is attempted on the DB
    assert scratch_dirs(rig.box) == []


def test_drill_fails_when_check_folders_fails(rig: Rig) -> None:
    rig.check_folders_rc = 1
    report = rig.run()
    assert not report.ok and not step(report, "check-folders").ok


# --------------------------------------------------------------------------- #
# the blob store's audit of the restored copy
# --------------------------------------------------------------------------- #


def put_a_blob_in_the_live_database(path: Path) -> None:
    """One blob of 1,000 bytes, which the first item of the database refers to (a message in the new
    form: an empty header block and a body)."""
    from sqlalchemy import select

    from pyexchangeserver.store import (
        Item,
        blobstore,
        create_db_engine,
        create_session_factory,
        session_scope,
    )

    engine = create_db_engine(f"sqlite:///{path}")
    with session_scope(create_session_factory(engine)) as s:
        blob_id = blobstore.put(s, b"x" * 1000)
        first = s.scalar(select(Item.id).order_by(Item.id).limit(1))
        s.connection().exec_driver_sql(
            "UPDATE item SET mime_head = ?, mime_body_id = ?, mime_len = 1000 WHERE id = ?",
            (b"", blob_id, first),
        )
    engine.dispose()


def old_schema_database(path: Path) -> None:
    """A database as it was before the blob store: migrated to the revision before it."""
    from alembic import command
    from alembic.config import Config as AlembicConfig

    repo = Path(__file__).resolve().parents[2]
    cfg = AlembicConfig(str(repo / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo / "migrations"))
    mp = pytest.MonkeyPatch()
    mp.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite:///{path}")
    try:
        command.upgrade(cfg, "b68654b2bed6")
    finally:
        mp.undo()


def test_the_drill_audits_the_blob_store_of_the_restored_copy_deeply(rig: Rig) -> None:
    report = rig.run()
    assert report.ok, report.summary()
    assert ["check-blobs", "--deep"] in rig.commands
    names = [s.name for s in report.steps]
    assert (
        names.index("check-folders")
        < names.index("check-blobs")
        < names.index("item counts vs live")
    )
    assert "hashed again" in step(report, "check-blobs").detail


def test_the_drill_passes_the_real_audit_of_a_migrated_copy_that_holds_blobs(rig: Rig) -> None:
    put_a_blob_in_the_live_database(rig.live)
    rig.real_check_blobs = True
    report = rig.run()
    assert report.ok, report.summary()
    assert "1 blobs" in step(report, "check-blobs").detail
    assert scratch_dirs(rig.box) == []


def test_the_drill_notes_a_copy_that_has_no_blob_store_yet_and_passes(rig: Rig) -> None:
    """Every backup taken before the migration that makes the blob store is such a copy: the drill
    must not fail the week the tooling is installed ahead of the deploy."""
    rig.live.unlink()
    old_schema_database(rig.live)
    rig.real_check_blobs = True
    report = rig.run()
    assert report.ok, report.summary()
    detail = step(report, "check-blobs").detail
    assert "not yet migrated" in detail and "schema_missing" in detail


def test_the_drill_fails_a_copy_whose_blobs_are_not_the_bytes_their_hash_is_of(rig: Rig) -> None:
    put_a_blob_in_the_live_database(rig.live)
    rig.real_check_blobs = True

    def damage(restored: Path) -> None:
        con = sqlite3.connect(restored)
        con.execute("DROP TRIGGER blob_data_write_once")  # (so that the damage can be done)
        con.execute("UPDATE blob_data SET data = zeroblob(1000)")
        con.commit()
        con.close()

    rig.restore_mutator = damage
    report = rig.run()
    assert not report.ok
    assert step(report, "integrity_check").ok  # (the file is a sound database: only its content is)
    assert (
        not step(report, "check-blobs").ok and "hash_mismatch" in step(report, "check-blobs").detail
    )
    assert scratch_dirs(rig.box) == []


def test_the_drill_fails_a_copy_with_a_count_that_is_wrong(rig: Rig) -> None:
    put_a_blob_in_the_live_database(rig.live)
    rig.real_check_blobs = True

    def miscount(restored: Path) -> None:
        con = sqlite3.connect(restored)
        con.execute("UPDATE blob SET refs = 0")  # the dangerous way: a referenced blob at zero
        con.commit()
        con.close()

    rig.restore_mutator = miscount
    report = rig.run()
    assert not report.ok
    assert "refs_too_low" in step(report, "check-blobs").detail


@pytest.mark.parametrize(
    ("code", "out", "err", "ok", "said"),
    [
        (
            0,
            "blob store: 3 blobs, 90 bytes; rows\ndeep: 3 blobs hashed again\nok: all\n",
            "",
            True,
            "3 blobs hashed again",
        ),
        (0, "", "", True, "ok"),
        (
            1,
            "VIOLATION schema_missing (schema): 2 -- ids blob, blob_data. x\n",
            "",
            True,
            "not yet migrated",
        ),
        (
            1,
            "VIOLATION schema_missing (schema): 2 -- ids blob. x\n"
            "VIOLATION hash_mismatch (blob): 1 -- ids 4. y\n",
            "",
            False,
            "hash_mismatch",
        ),
        (1, "VIOLATION refs_too_low (blob): 1 -- ids 4. y\n", "", False, "refs_too_low"),
        (
            2,
            "",
            "usage: pyexchange-admin\n... invalid choice: 'check-blobs' (choose from ...)\n",
            True,
            "not yet deployed",
        ),
        (2, "", "no database at /x\n", False, "no database"),
        (124, "", "timed out after 1800s: pyexchange-admin", False, "timed out"),
        (127, "", "command not found: /x/pyexchange-admin", False, "not found"),
        (1, "Traceback ...", "boom", False, "exit 1"),
    ],
)
def test_the_audit_of_the_blob_store_is_read_as_a_pass_a_note_or_a_failure(
    code: int, out: str, err: str, ok: bool, said: str
) -> None:
    verdict, detail = drill.blobs_verdict(Completed(code, out, err))
    assert verdict is ok and said in detail, (verdict, detail)


def test_the_drill_fails_when_the_audit_cannot_be_run_at_all(rig: Rig) -> None:
    rig.check_blobs = (124, "", "timed out after 1800s: pyexchange-admin")
    report = rig.run()
    assert not report.ok and not step(report, "check-blobs").ok
    assert scratch_dirs(rig.box) == []


def test_drill_fails_without_any_config_bundle(rig: Rig) -> None:
    rig.bucket.objects.clear()
    report = rig.run()
    assert not report.ok and step(report, "config bundle").detail.startswith("no bundle under")


def test_drill_fails_when_the_newest_bundle_is_old(rig: Rig) -> None:
    rig.bucket.objects.clear()
    rig.add_bundle(rig.today - timedelta(days=5))
    report = rig.run()
    assert not report.ok and not step(report, "config bundle age").ok


def test_drill_fails_on_a_bundle_that_lost_the_key_material_or_is_damaged(rig: Rig) -> None:
    key = f"{rig.box.config_prefix}{rig.today}.tar.gz"
    data, meta = rig.bucket.objects[key]
    rig.bucket.objects[key] = (data[: len(data) // 2], meta)  # truncated download
    report = rig.run()
    assert not report.ok
    assert (
        not step(report, "config bundle checksum").ok
        or not step(report, "config bundle contents").ok
    )
    assert scratch_dirs(rig.box) == []


def test_drill_fails_if_the_bucket_serves_objects_without_the_key(rig: Rig) -> None:
    rig.bucket.unencrypted = True
    report = rig.run()
    assert not report.ok
    assert (
        not step(report, "encrypted at rest").ok
        and "WITHOUT the key" in step(report, "encrypted at rest").detail
    )


def test_drill_probes_a_litestream_object_and_the_bundle_for_encryption(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.bucket.objects["pyexchange/db/0009/0000000000000001-0000000000000001.ltx"] = (b"x", {})
    probed: list[str] = []
    orig = rig.bucket.readable_without_key

    def spy(key: str) -> bool:
        probed.append(key)
        return orig(key)

    monkeypatch.setattr(rig.bucket, "readable_without_key", spy)
    assert rig.run().ok
    assert any("/db/0009/" in k for k in probed) and any(k.endswith(".tar.gz") for k in probed)


def test_drill_uses_the_newest_of_several_bundles(rig: Rig) -> None:
    rig.add_bundle(rig.today - timedelta(days=1))
    report = rig.run()
    assert report.ok
    assert f"{rig.today}.tar.gz" in step(report, "config bundle age").detail


def test_drill_refuses_to_run_without_free_space(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    class Usage:
        free = 1024

    monkeypatch.setattr(drill.shutil, "disk_usage", lambda p: Usage)
    report = rig.run()
    assert not report.ok and report.steps[0].name == "free space"
    assert scratch_dirs(rig.box) == []


def test_main_records_success_and_failure_and_alerts_only_on_failure(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("etc_dir", "backup_dir", "state_dir", "app_env_file", "drill_tmp"):
        monkeypatch.setenv(f"PYX_OPS_{name.upper()}", str(getattr(rig.box, name)))
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        drill, "send_ntfy", lambda url, title, msg, **kw: sent.append((title, msg)) or True
    )
    monkeypatch.setattr(drill, "make_bucket", lambda secrets: rig.bucket)
    report = drill.DrillReport()
    report.add("restore latest", True, "fine")
    monkeypatch.setattr(drill, "run_drill", lambda settings, secrets, bucket, **kw: report)
    assert drill.main([]) == 0
    assert read_json(rig.box.state_dir / "last_restore_drill.json")["ok"] is True
    assert sent == []
    report.add(
        "item counts vs live",
        False,
        "mailbox 1: live has 100 items, the restore 3 (allowed drift 5)",
    )
    assert drill.main([]) == 1
    rec = read_json(rig.box.state_dir / "last_restore_drill.json")
    assert rec["ok"] is False and rec["last_success"]  # the earlier success is remembered
    assert len(sent) == 1 and "RESTORE DRILL FAILED" in sent[0][0]
    assert "live has 100 items" in sent[0][1] and "AKIATESTACCESSKEY123" not in sent[0][1]


def test_main_turns_an_unexpected_exception_into_a_failed_drill(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("etc_dir", "backup_dir", "state_dir", "app_env_file", "drill_tmp"):
        monkeypatch.setenv(f"PYX_OPS_{name.upper()}", str(getattr(rig.box, name)))
    sent: list[str] = []
    monkeypatch.setattr(drill, "send_ntfy", lambda url, title, msg, **kw: sent.append(msg) or True)

    def boom(secrets: Secrets) -> object:
        raise drill.S3Error("missing backup settings: PYX_BACKUP_BUCKET")

    monkeypatch.setattr(drill, "make_bucket", boom)
    assert drill.main([]) == 1
    assert read_json(rig.box.state_dir / "last_restore_drill.json")["ok"] is False
    assert sent and "missing backup settings" in sent[0]


# --------------------------------------------------------------------------- #
# the real thing: Litestream 0.5 restoring from a `file` replica
# --------------------------------------------------------------------------- #


def litestream_config(path: Path, db: Path, replica: Path, meta: Path) -> None:
    path.write_text(
        f"dbs:\n  - path: {db}\n    meta-path: {meta}\n"
        f"    replica:\n      type: file\n      path: {replica}\n",
        encoding="utf-8",
    )


def test_real_litestream_restore_drill_against_a_file_replica(
    box: Settings, tmp_path: Path, litestream_bin: str
) -> None:
    live = tmp_path / "live.db"
    make_db(live, {"a@x.test": 25, "b@x.test": 9})
    box.app_env_file.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{live}\n", encoding="utf-8")
    litestream_config(box.litestream_config, live, tmp_path / "replica", tmp_path / "meta")
    # replicate once (snapshot + the WAL), the way the daemon would
    done = subprocess.run(
        [litestream_bin, "replicate", "-once", "-config", str(box.litestream_config)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert any((tmp_path / "replica").rglob("*.ltx"))
    # the live database moves on a little after the backup (drift the drill must tolerate)
    add_items(live, {"a@x.test": 1})
    bucket = FakeBucket()
    out = tmp_path / "b.tar.gz"
    bundle.build_bundle(box, out)
    import hashlib
    from datetime import UTC, datetime

    today = datetime.now(UTC).date()
    bucket.objects[f"{box.config_prefix}{today}.tar.gz"] = (
        out.read_bytes(),
        {"sha256": hashlib.sha256(out.read_bytes()).hexdigest()},
    )
    settings = replace(box, litestream_bin=litestream_bin)
    report = drill.run_drill(
        settings, Secrets(), bucket
    )  # the REAL restore + the REAL check-folders
    assert report.ok, report.summary()
    assert "25" not in step(report, "item counts vs live").detail
    assert scratch_dirs(box) == []


def test_real_litestream_drill_detects_a_replica_that_is_behind(
    box: Settings, tmp_path: Path, litestream_bin: str
) -> None:
    live = tmp_path / "live.db"
    make_db(live, {"a@x.test": 40})
    box.app_env_file.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{live}\n", encoding="utf-8")
    litestream_config(box.litestream_config, live, tmp_path / "replica", tmp_path / "meta")
    subprocess.run(
        [litestream_bin, "replicate", "-once", "-config", str(box.litestream_config)],
        capture_output=True,
        timeout=120,
        check=True,
    )
    add_items(live, {"a@x.test": 80})  # 80 more items that were never replicated
    bucket = FakeBucket()
    out = tmp_path / "b.tar.gz"
    bundle.build_bundle(box, out)
    from datetime import UTC, datetime

    bucket.objects[f"{box.config_prefix}{datetime.now(UTC).date()}.tar.gz"] = (out.read_bytes(), {})
    settings = replace(box, litestream_bin=litestream_bin)
    report = drill.run_drill(settings, Secrets(), bucket)
    assert not report.ok
    assert not step(report, "item counts vs live").ok


def test_real_litestream_wrong_or_missing_copy_fails_to_restore(
    box: Settings, tmp_path: Path, litestream_bin: str
) -> None:
    live = tmp_path / "live.db"
    make_db(live, {"a@x.test": 3})
    box.app_env_file.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{live}\n", encoding="utf-8")
    litestream_config(box.litestream_config, live, tmp_path / "empty-replica", tmp_path / "meta")
    (tmp_path / "empty-replica").mkdir()
    settings = replace(box, litestream_bin=litestream_bin)
    report = drill.run_drill(settings, Secrets(), FakeBucket())
    assert not report.ok and not step(report, "restore latest").ok
    assert scratch_dirs(box) == []


def test_drill_scratch_dir_is_private(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []
    orig = rig.runner

    def spy(cmd: list[str], **kw: Any) -> Completed:
        if cmd[1:2] == ["restore"]:
            seen.append(Path(cmd[cmd.index("-o") + 1]).parent.stat().st_mode & 0o777)
        return orig(cmd, **kw)

    monkeypatch.setattr(rig, "runner", spy)
    assert rig.run().ok
    assert seen == [0o700]


def test_the_scratch_directory_the_drill_makes_is_private(rig: Rig) -> None:
    # on a Docker install it is made in the volume; nobody else may list or write the mail copies
    assert not rig.box.drill_tmp.exists()
    assert rig.run().ok
    assert rig.box.drill_tmp.stat().st_mode & 0o777 == 0o700
