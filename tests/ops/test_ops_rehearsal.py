"""The deploy's tooling for the blob store's new form: what a deploy says about the way back,
and the rehearsal on a restored copy of the live database.

* ``deploy.sh`` says in its dry run, and in the summary of a real deploy, what the deploy changes
  for the way back: after it, release N writes the blob store's new form, so a code rollback runs
  ``unshare-blobs`` first. Only when the target code writes the new form and the database's code
  does not. ``pyx-rollback``'s warning (``test_ops_deploy.py``) is completed: a count
  that cannot be made is said, and the recipe a failed deploy prints works when the code is
  already back. The other direction is refused: a deploy of code that does not write the new
  form onto a database that holds rows in it is a rollback by another name, and stops before it
  changes anything (``--force`` goes on; the dry run says so; a count that cannot be made does not
  refuse).
* ``pyxops.rehearsal``: one command, run by the orchestrator once before the deploy, that
  restores the latest replica into a 0700 directory, runs the migration and the backfill and the
  way back on the copy, proves with a SHA-256 of every message and file that nothing changed, and
  prints counts, sizes, timings, row ids and digests, never a header, a subject, an address, a file
  name or a body. These tests run it on synthetic databases only: a copy of
  ``tests/fixtures/legacy_world.sqlite`` and a database seeded with canary strings in every header,
  subject, address, file name and body. The restore is a stand-in that copies a file; nothing
  reaches the backup bucket.

The new modules are imported inside the tests (``module(...)``), so that on the code before this
item each test fails by itself, not the whole file at once.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from pyxops.common import Completed

from .test_ops_deploy import NEW_FORM_MARKER, Lab

REPO = Path(__file__).resolve().parents[2]
OPS = REPO / "deployment" / "ops"
FIXTURE = REPO / "tests" / "fixtures" / "legacy_world.sqlite"
#: The revision the live database is at: the one before the blob store (M1 is next, M2 after it).
LIVE_REVISION = "b68654b2bed6"
FIXTURE_REVISION = "2cff3f343a9d"


def module(name: str) -> ModuleType:
    """A module of this item, imported when a test runs (see the module docstring)."""
    return importlib.import_module(f"pyxops.{name}")


@pytest.fixture(autouse=True)
def _the_restore_is_always_a_stand_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing here may run the box's Litestream or reach the backup bucket: every restore is given
    a stand-in (the CLI tests name a script that copies a file; the others pass ``restore=``)."""
    from pyxops import drill

    original = drill.restore_latest

    def restore_latest(
        settings: Any, secrets: Any, db_path: Path, out: Path, runner: Any = None
    ) -> Completed:
        assert runner is not None, "a test would have run the real Litestream"
        return original(settings, secrets, db_path, out, runner)

    monkeypatch.setattr(drill, "restore_latest", restore_latest)


# =============================================================================================
# 1 and 2: what a deploy says about the way back; pyx-rollback's warning, completed
# =============================================================================================


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def test_the_dry_run_says_what_the_deploy_changes_for_the_way_back(lab: Lab) -> None:
    release_n = lab.commit_writing_the_new_form("release-n", lab.m2)
    head = lab.head()
    r = lab.deploy("--dry-run", "release-n")
    assert r.code == 0, r.text
    assert "way back:" in r.out and release_n[:10] in r.out and lab.m2[:10] in r.out
    assert (
        "unshare-blobs" in r.out
        and "docs/operations.md, Rolling back across the blob store" in r.out
    )
    assert "nothing was changed" in r.out
    assert lab.head() == head and lab.shim_log() == [] and lab.backups_made() == []


def test_the_dry_run_says_nothing_of_the_way_back_when_the_target_does_not_write_the_new_form(
    lab: Lab,
) -> None:
    for ref in ("ff", "main"):  # (a new commit without the accessor; a redeploy)
        r = lab.deploy("--dry-run", ref)
        assert r.code == 0, r.text
        assert "way back" not in r.text and "unshare-blobs" not in r.text


def test_the_dry_run_says_nothing_when_the_database_s_code_writes_the_new_form_already(
    lab: Lab,
) -> None:
    lab.commit_writing_the_new_form("release-n", lab.m2)
    lab.git("checkout", "-q", "-B", "main", "release-n")  # (the live checkout runs release N)
    lab.git("checkout", "-q", "-b", "next")
    (lab.app / "later.txt").write_text("release N+1 has the accessor too\n", encoding="utf-8")
    lab.git("add", ".")
    lab.git("commit", "-q", "-m", "release N+1")
    lab.git("checkout", "-q", "main")
    r = lab.deploy("--dry-run", "next")
    assert r.code == 0, r.text
    # a deploy that moves the code, and changes nothing for the way back
    assert "fast-forward" in r.out
    assert "way back" not in r.text and "unshare-blobs" not in r.text


def test_the_summary_of_a_real_deploy_says_it_too_and_so_does_the_notification(lab: Lab) -> None:
    release_n = lab.commit_writing_the_new_form("release-n", lab.m2)
    r = lab.deploy("release-n")
    assert r.code == 0, r.text
    assert lab.head() == release_n
    assert (
        "way back:" in r.out
        and "unshare-blobs" in r.out
        and "Rolling back across the blob store" in r.out
    )
    assert "to undo: pyx-rollback" in r.out  # (what it said before stays)
    prio, title, message = lab.notifications()[-1]
    assert prio == "low" and title.startswith("[pyx] deployed")
    assert "unshare-blobs" in message


def test_the_summary_of_an_ordinary_deploy_is_what_it_was(lab: Lab) -> None:
    r = lab.deploy("ff")
    assert r.code == 0, r.text
    assert "way back" not in r.text and "unshare-blobs" not in r.text
    assert "unshare" not in lab.notifications()[-1][2]


def test_the_file_that_says_the_code_writes_the_new_form_is_in_this_tree_and_is_what_does(
    tmp_path: Path,
) -> None:
    """The marker is a path in git, which is all a deploy that has not checked the target out can
    ask. It is the accessor: the file that makes ``Item.mime_blob`` write head and reference."""
    lib = (OPS / "lib.sh").read_text(encoding="utf-8")
    found = re.search(r'PYX_NEW_FORM_MARKER="\$\{PYX_NEW_FORM_MARKER:-([^}]+)\}"', lib)
    assert found is not None and found.group(1) == NEW_FORM_MARKER
    assert (REPO / NEW_FORM_MARKER).is_file()

    from blob_schema_support import make_db, seed_world
    from pyexchangeserver.store import Item, session_scope

    db = make_db(tmp_path)
    try:
        with session_scope(db.factory) as session:
            world = seed_world(session)
            item = Item(
                mailbox_id=world.mailbox_id,
                folder_id=world.folder_id,
                mid=1,
                added_to_folder_cn=1,
                change_number=1,
            )
            item.mime_blob = b"A: b\r\n\r\nbody"
            session.add(item)
        with contextlib.closing(sqlite3.connect(db.path)) as con:
            row = con.execute(
                "SELECT mime_head IS NOT NULL, mime_blob IS NULL FROM item"
            ).fetchone()
        assert row == (1, 1)  # the new form is written, and the old column is not
    finally:
        db.engine.dispose()


def test_a_rollback_whose_count_cannot_be_made_says_so_and_goes_on(lab: Lab) -> None:
    """The count is made by ``pyxops.newform`` of the installed copy of the tooling, which arrives
    only with ``install.sh``: a box whose copy is older than the checkout has none, and silence
    would read as "no such rows" in the one case the check exists for. A rollback is the emergency
    exit: it says so, and does not stop."""
    lab.deploy("ff")
    broken = lab.root / "no-newform-here"
    shutil.copytree(OPS / "pyxops", broken / "pyxops")
    (broken / "pyxops" / "newform.py").unlink()  # (the installed copy of the tooling lacks it)
    r = lab.rollback(PYX_OPS_LIB=str(broken))
    assert r.code == 0, r.text
    assert (
        "could not be counted" in r.err
        and "install.sh" in r.err
        and "Rolling back across the blob store" in r.err
    )
    assert "unshare-blobs" not in r.text  # (it is not claiming rows it did not count)
    assert lab.head() == lab.m2


def test_a_rollback_that_counted_none_says_nothing_of_it(lab: Lab) -> None:
    lab.deploy("ff")
    lab.hold_new_form_rows(items=0, attachments=0, outbound=0)
    r = lab.rollback()
    assert r.code == 0, r.text
    assert "could not be counted" not in r.text


def test_the_recipe_after_a_failed_deploy_names_the_release_that_wrote_the_rows(lab: Lab) -> None:
    """The failed deploy has put the code back, and the code it put back has no ``unshare-blobs``:
    the recipe says to check the release that wrote the rows out again for the length of the
    command, and what it ends with, ``pyx-rollback``, puts the code back where the deploy found
    it."""
    release_n = lab.commit_writing_the_new_form("release-n", lab.m2)  # (the release that writes it)
    rows = lab.hold_new_form_rows(items=3, attachments=0, outbound=0)
    lab.make_bad(lab.bad_smoke, release_n)
    r = lab.deploy("release-n")
    assert r.code == 2, r.text
    assert "3 rows in the blob store's new form" in r.err
    assert f"git checkout --detach {release_n[:10]}" in r.err
    assert "uv sync --frozen" in r.err and "pyexchange-admin unshare-blobs" in r.err
    assert "is no longer checked out" in r.err and "Rolling back across the blob store" in r.err
    assert lab.head() == lab.m2

    # the recipe's commands, in the printed order: the release that wrote the rows is checked out,
    # unshare-blobs runs (here: the rows are given back), and pyx-rollback puts the code back
    lab.git("checkout", "-q", "--detach", release_n)
    with sqlite3.connect(rows) as con:
        con.execute("UPDATE item SET mime_head = NULL")
    back = lab.rollback()
    assert back.code == 0, back.text
    assert lab.head() == lab.m2 and lab.branch() == "main"


def test_the_recipe_before_a_rollback_is_the_one_it_was(lab: Lab) -> None:
    lab.deploy("ff")
    lab.hold_new_form_rows(items=1, attachments=0, outbound=0)
    r = lab.rollback("--dry-run")
    assert "pyexchange-admin unshare-blobs" in r.err and "still installed" in r.err
    assert "git checkout --detach" not in r.err


# ---- the deploy that goes back across the new form: pyx-rollback's road, not pyx-deploy's ----


def going_back(lab: Lab, kind: str) -> tuple[list[str], str]:
    """The arguments of a deploy to code that does not write the new form (no accessor in its tree),
    and the commit it names: an older commit by ``--checkout``, a ``--merge``, a fast-forward to a
    newer commit, a redeploy of the code that is checked out."""
    return {
        "older": (["--checkout", lab.c1], lab.c1),
        "merge": (["--merge", "side"], lab.s2),
        "forward": (["ff"], lab.f3),
        "redeploy": (["main"], lab.m2),
    }[kind]


def without_newform(lab: Lab) -> Path:
    """A copy of the tooling as an older install has it: no ``pyxops.newform``, so no count."""
    broken = lab.root / "no-newform-here"
    shutil.copytree(OPS / "pyxops", broken / "pyxops")
    (broken / "pyxops" / "newform.py").unlink()
    return broken


@pytest.mark.parametrize("kind", ["older", "merge", "forward", "redeploy"])
def test_a_deploy_of_code_that_cannot_read_the_rows_is_refused_before_it_changes_anything(
    lab: Lab, kind: str
) -> None:
    """Code that does not write the new form reads such a row as having no message: deploying it
    onto a database that holds rows in it goes back across them, which is ``pyx-rollback``'s road
    (``unshare-blobs`` first, then the rollback that counts and asks), not this one's. Whichever
    way the code is moved (a checkout of an older commit, a merge, a fast-forward, a redeploy)."""
    lab.hold_new_form_rows(items=2, attachments=1, outbound=1)
    args, target = going_back(lab, kind)
    head = lab.head()
    r = lab.deploy(*args)
    assert r.code == 1, r.text
    # the counts, what the code does with such a row, and the way back
    assert "4 rows in the blob store's new form (2 items, 1 attachments, 1 queued sends)" in r.err
    assert "reads such a row as having no message" in r.err
    assert "pyexchange-admin unshare-blobs" in r.err and f"pyx-rollback {target[:10]}" in r.err
    assert "Rolling back across the blob store" in r.err and "--force" in r.err
    assert "refused" in r.err and "nothing was changed" in r.err
    # nothing was changed: not the code, not a database copy, not a record, not the monitor
    assert lab.head() == head and lab.branch() == "main"
    assert lab.shim_log() == [] and lab.backups_made() == []
    assert not lab.state.exists() and not lab.monitor_state.exists()
    assert lab.notifications() == []


def test_force_deploys_across_the_rows_anyway(lab: Lab) -> None:
    lab.hold_new_form_rows(items=2, attachments=1, outbound=1)
    r = lab.deploy("--force", "--checkout", lab.c1)
    assert r.code == 0, r.text
    assert lab.head() == lab.c1
    assert "4 rows in the blob store's new form" in r.err  # (it is still told)
    assert "--force: deploying across them" in r.out
    assert len(lab.backups_made()) == 1 and lab.restarts() == 1  # (and it is a whole deploy)
    assert lab.notifications()[-1][0] == "low"


def test_the_dry_run_prints_the_same_warning_and_says_the_real_deploy_would_refuse(
    lab: Lab,
) -> None:
    """Like its other refusals before a change (a dirty tree, an unknown ref, an older ref), the dry
    run ends in the refusal and exits 1."""
    lab.hold_new_form_rows(items=2, attachments=1, outbound=1)
    head = lab.head()
    r = lab.deploy("--dry-run", "--checkout", lab.c1)
    assert r.code == 1, r.text
    assert "4 rows in the blob store's new form (2 items, 1 attachments, 1 queued sends)" in r.err
    assert f"pyx-rollback {lab.c1[:10]}" in r.err and "pyexchange-admin unshare-blobs" in r.err
    assert "[dry-run] the real deploy would refuse" in r.err
    assert lab.head() == head and lab.shim_log() == [] and lab.backups_made() == []
    assert not lab.state.exists() and not lab.monitor_state.exists()


def test_the_dry_run_with_force_says_the_real_deploy_would_go_on_and_shows_the_plan(
    lab: Lab,
) -> None:
    lab.hold_new_form_rows(items=2, attachments=1, outbound=1)
    head = lab.head()
    r = lab.deploy("--dry-run", "--force", "--checkout", lab.c1)
    assert r.code == 0, r.text
    assert "4 rows in the blob store's new form" in r.err
    assert "[dry-run] --force: the real deploy would go on across them" in r.out
    assert "would: uv sync --frozen" in r.out and "nothing was changed" in r.out
    assert lab.head() == head and lab.shim_log() == [] and lab.backups_made() == []


def test_a_count_that_cannot_be_made_is_said_and_does_not_refuse_the_deploy(lab: Lab) -> None:
    """The same rule as ``pyx-rollback``'s: silence would read as "no such rows" in the one case
    the check exists for, and a refusal on a count nobody could make would stop a deploy for
    nothing the operator can see."""
    broken = without_newform(lab)
    dry = lab.deploy("--dry-run", "--checkout", lab.c1, PYX_OPS_LIB=str(broken))
    assert dry.code == 0, dry.text
    assert "could not be counted" in dry.err and "install.sh" in dry.err
    real = lab.deploy("--checkout", lab.c1, PYX_OPS_LIB=str(broken))
    assert real.code == 0, real.text
    assert "could not be counted" in real.err and "Rolling back across the blob store" in real.err
    assert "refuse" not in real.text and lab.head() == lab.c1


def test_a_target_that_writes_the_new_form_is_not_asked_about_the_rows(lab: Lab) -> None:
    """Said nothing new: the rows are readable by that code, so nothing is counted for it (not
    even a count that cannot be made is mentioned), whatever the database holds."""
    release_n = lab.commit_writing_the_new_form("release-n", lab.m2)
    lab.hold_new_form_rows(items=2, attachments=1, outbound=1)
    dry = lab.deploy("--dry-run", "release-n", PYX_OPS_LIB=str(without_newform(lab)))
    assert dry.code == 0, dry.text
    assert "could not be counted" not in dry.text
    assert "rows in the blob store's new form" not in dry.text and "refuse" not in dry.text
    real = lab.deploy("release-n")
    assert real.code == 0, real.text
    assert "rows in the blob store's new form" not in real.text and "refuse" not in real.text
    assert lab.head() == release_n


def test_a_database_with_no_rows_in_the_new_form_does_not_stop_a_deploy_of_older_code(
    lab: Lab,
) -> None:
    lab.hold_new_form_rows(items=0, attachments=0, outbound=0)  # (legacy rows only)
    r = lab.deploy("--checkout", lab.c1)
    assert r.code == 0, r.text
    assert "rows in the blob store's new form" not in r.text and "refuse" not in r.text
    assert lab.head() == lab.c1


# =============================================================================================
# 3: the rehearsal. Synthetic worlds, fakes, and a way to run it
# =============================================================================================

#: What the canary world holds in every place a header, a subject, an address, a file name or a
#: body is kept, in the messages and in the columns that are read from them. None of it may reach
#: what the rehearsal prints, or a file it leaves. (A marker that no path in a test contains.)
C_HEADER = "QZKhdr41c9e"
C_SUBJECT = "QZKsub8b2f4"
C_ADDRESS = "qzkadr3e7d@qzkdomain6b.example"
C_DISPLAY = "QZKdisp5a90"
C_FILENAME = "QZKfil90d1c.pdf"
C_BODY = "QZKbod0f6e1"
CANARIES = (C_HEADER, C_SUBJECT, C_ADDRESS, C_DISPLAY, C_FILENAME, C_BODY)


def stamp_and_downgrade(database: Path, from_revision: str) -> None:
    """Make the file the database of the live box: at the revision before the blob store, as
    ``alembic`` leaves a file it stamped at ``from_revision`` and downgraded."""
    from alembic import command
    from alembic.config import Config as AlembicConfig

    config = AlembicConfig(str(REPO / "alembic.ini"))
    config.set_main_option("script_location", str(REPO / "migrations"))
    patch = pytest.MonkeyPatch()
    patch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite:///{database}")
    try:
        command.stamp(config, from_revision)
        command.downgrade(config, LIVE_REVISION)
    finally:
        patch.undo()


def head_revision() -> str:
    """The head of the migrations of this tree: a world made with ``init_schema`` has the schema of
    the models, so it is the head's, and is stamped there before it is taken back."""
    from alembic.config import Config as AlembicConfig
    from alembic.script import ScriptDirectory

    config = AlembicConfig(str(REPO / "alembic.ini"))
    config.set_main_option("script_location", str(REPO / "migrations"))
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    return head


def legacy_world(path: Path) -> Path:
    """A copy of ``tests/fixtures/legacy_world.sqlite`` (what the release before the blob store
    wrote: every message and file in the old columns), taken back to the revision the live database
    is at, so that the migration to head has the work it will have."""
    shutil.copyfile(FIXTURE, path)
    path.chmod(0o600)
    stamp_and_downgrade(path, FIXTURE_REVISION)
    return path


def canary_world(path: Path) -> Path:
    """A mailbox whose address, messages, recipients, file names and bodies all carry canaries, in
    the old columns, at the revision before the blob store."""
    import base64

    from sqlalchemy import select

    from pyexchangeserver.store import (
        Attachment,
        Folder,
        Item,
        OutboundMessage,
        Recipient,
        create_db_engine,
        create_session_factory,
        create_user,
        init_schema,
        session_scope,
    )

    pdf = b"%PDF-1.4 " + C_BODY.encode() + bytes(range(256)) * 40
    attachment = base64.encodebytes(pdf).decode().replace("\n", "\r\n")

    def message(n: int) -> bytes:
        return (
            f'From: "{C_DISPLAY}" <{C_ADDRESS}>\r\nTo: {C_ADDRESS}\r\n'
            f"Subject: {C_SUBJECT} {n}\r\nX-{C_HEADER}: {C_HEADER}\r\n"
            "MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=qzk\r\n\r\n"
            f"--qzk\r\nContent-Type: text/plain\r\n\r\n{C_BODY} {n}\r\n"
            f'--qzk\r\nContent-Type: application/pdf; name="{C_FILENAME}"\r\n'
            f'Content-Disposition: attachment; filename="{C_FILENAME}"\r\n'
            f"Content-Transfer-Encoding: base64\r\n\r\n{attachment}--qzk--\r\n"
        ).encode()

    engine = create_db_engine(f"sqlite:///{path}")
    try:
        init_schema(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as s:
            user = create_user(s, C_ADDRESS, "pw-for-tests", display_name=C_DISPLAY)
            mailbox = user.mailbox
            assert mailbox is not None
            inbox = s.scalar(
                select(Folder).where(
                    Folder.mailbox_id == mailbox.id, Folder.special_role == "inbox"
                )
            )
            assert inbox is not None
            for n in range(1, 5):
                mid, cn = mailbox.next_object_id, mailbox.next_change_number
                mailbox.next_object_id, mailbox.next_change_number = mid + 1, cn + 1
                raw = message(n)
                item = Item(
                    mailbox_id=mailbox.id,
                    folder_id=inbox.id,
                    mid=mid,
                    added_to_folder_cn=cn,
                    change_number=cn,
                    subject=f"{C_SUBJECT} {n}",
                    size=len(raw),
                    # a text body over 256 KiB on the last one: question 4's probe has one to count
                    body=(f"{C_BODY} " * 50000) if n == 4 else f"{C_BODY} {n}",
                    mime_blob_legacy=raw,
                )
                s.add(item)
                s.flush()
                s.add(
                    Recipient(
                        item_id=item.id,
                        recipient_type=1,
                        email_address=C_ADDRESS,
                        display_name=C_DISPLAY,
                    )
                )
                # the same file in every message: the store keeps it once
                s.add(
                    Attachment(
                        item_id=item.id,
                        attach_number=1,
                        name=C_FILENAME,
                        content_type="application/pdf",
                        size=len(pdf),
                        content_legacy=pdf,
                    )
                )
            s.add(
                OutboundMessage(
                    envelope_from=C_ADDRESS,
                    envelope_to=json.dumps([C_ADDRESS]),
                    state="queued",
                    mime_blob_legacy=message(9),
                )
            )
    finally:
        engine.dispose()
    stamp_and_downgrade(path, head_revision())
    return path


@pytest.fixture(scope="session")
def old_fixture_world(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return legacy_world(tmp_path_factory.mktemp("worlds") / "legacy-world.db")


@pytest.fixture(scope="session")
def old_canary_world(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = canary_world(tmp_path_factory.mktemp("worlds") / "canary-world.db")
    held = path.read_bytes()  # (the world is not vacuous: every canary is in the file)
    for canary in CANARIES:
        assert canary.encode() in held, canary
    return path


@dataclass
class Result:
    code: int
    out: str
    err: str

    @property
    def text(self) -> str:
        return self.out + self.err


def write_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


@dataclass
class Rig:
    """The box of one run: where the stand-in restore finds its file, the live paths the run must
    leave alone, the scratch root, the releases (this tree, or a stand-in that can be told to
    misbehave), and the logs the stand-ins write."""

    root: Path
    source: Path
    release: Path
    previous: Path
    checkout: Path
    live: Path
    scratch: Path
    home: Path
    tmp: Path
    scope: Path
    scope_log: Path
    restore_log: Path
    modes: Path
    previous_log: Path
    blocker: Path
    mode_file: Path
    env: dict[str, str]

    def argv(self, *extra: str) -> list[str]:
        scope = f"{self.scope} --user --scope --quiet -p MemoryMax=2G -p MemorySwapMax=1G --"
        return [
            sys.executable,
            "-m",
            "pyxops.rehearsal",
            "--previous-dir",
            str(self.previous),
            "--scratch-root",
            str(self.scratch),
            "--release-dir",
            str(self.release),
            "--scope-command",
            scope,
            "--disk-limit-percent",
            "99.9",
            *extra,
        ]

    def run(self, *extra: str, timeout: float = 600) -> Result:
        done = subprocess.run(
            self.argv(*extra),
            cwd=OPS,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return Result(done.returncode, done.stdout, done.stderr)

    def start(self, *extra: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            self.argv(*extra),
            cwd=OPS,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def mode(self, mode: str) -> None:
        """What the stand-in release does when it is asked for the backfill: ``pass`` (what the real
        one does), ``block`` (waits, after writing its pid), ``mutate`` (changes one byte of a
        message in its old column and then runs the real one), ``fail`` (an exception whose
        statement has a subject as a bound parameter), ``destroy`` (runs the real one and then
        empties one message's old column, which the soak is to keep)."""
        self.mode_file.write_text(mode, encoding="utf-8")

    def scratch_entries(self) -> list[Path]:
        return sorted(self.scratch.iterdir())

    def left_behind(self) -> list[Path]:
        """Every file a run could have left outside the places the test made for it."""
        found: list[Path] = []
        for directory in (self.scratch, self.home, self.tmp, self.checkout):
            found.extend(p for p in directory.rglob("*") if p.is_file())
        return found


FAKE_ADMIN = """\
mode=$(cat "{mode}" 2>/dev/null || echo pass)
if [[ "$*" == "store-blobs" ]]; then
  case "$mode" in
    block) echo $$ > "{blocker}"; exec sleep 300 ;;
    mutate) "{python}" "{mutate}" ;;
    fail) "{python}" "{fail}"; exit $? ;;
    destroy) "{python}" "{shim}" "$@"; code=$?; "{python}" "{destroy}"; exit $code ;;
  esac
fi
exec "{python}" "{shim}" "$@"
"""

#: The real ``pyexchange-admin``, on a disk of its own: the backfill waits while the disk of its
#: database is at or above 85 %, and whether the box this runs on is below that is no business of
#: a test of the rehearsal (the wait has its own tests, in test_admin and test_ops_newform).
SHIM = """\
import shutil
import sys

shutil.disk_usage = lambda path: shutil._ntuple_diskusage(100 << 30, 10 << 30, 90 << 30)

from pyexchangeserver.admin.cli import main

sys.exit(main())
"""

MUTATE = """\
import os, sqlite3
path = os.environ["PYEXCHANGE_DATABASE_URL"].split(":///", 1)[1]
con = sqlite3.connect(path)
row = con.execute(
    "SELECT id, mime_blob FROM item WHERE mime_blob IS NOT NULL AND length(mime_blob) > 100 "
    "ORDER BY id LIMIT 1"
).fetchone()
data = bytearray(row[1])
data[-1] ^= 0x01  # one byte of the message, in the old column, before the real backfill converts it
con.execute("UPDATE item SET mime_blob = ? WHERE id = ?", (bytes(data), row[0]))
con.commit()
"""

DESTROY = """\
import os, sqlite3
path = os.environ["PYEXCHANGE_DATABASE_URL"].split(":///", 1)[1]
con = sqlite3.connect(path)
# a backfill that does not keep the legacy bytes: one message's old column is emptied
con.execute(
    "UPDATE item SET mime_blob = NULL WHERE id = "
    "(SELECT min(id) FROM item WHERE mime_blob IS NOT NULL AND mime_head IS NOT NULL)"
)
con.commit()
"""

FAIL = """\
import os, sqlite3
from sqlalchemy import create_engine, text
path = os.environ["PYEXCHANGE_DATABASE_URL"].split(":///", 1)[1]
subject = sqlite3.connect(path).execute(
    "SELECT subject FROM item WHERE subject != '' ORDER BY id LIMIT 1"
).fetchone()[0]
engine = create_engine(f"sqlite:///{path}")  # (a plain engine: its errors show the parameters)
statement = text("INSERT INTO item (id, subject) VALUES (:i, :s)")
with engine.begin() as connection:
    connection.execute(statement, {"i": 1, "s": subject})
"""


def stand_in_release(root: Path, mode_file: Path, blocker: Path) -> Path:
    """A release directory that is this tree's virtual environment, migrations and Alembic
    configuration (linked), and whose ``pyexchange-admin`` is a script that runs this tree's (on a
    disk that is 10 % full: see ``SHIM``), except for the backfill, which it can be told to
    misbehave in (:meth:`Rig.mode`)."""
    release = root / "release"
    venv = release / ".venv"
    (venv / "bin").mkdir(parents=True)
    for name in ("python", "alembic"):
        (venv / "bin" / name).symlink_to(REPO / ".venv" / "bin" / name)
    shutil.copyfile(REPO / ".venv" / "pyvenv.cfg", venv / "pyvenv.cfg")
    (venv / "lib").symlink_to(REPO / ".venv" / "lib")
    (release / "alembic.ini").symlink_to(REPO / "alembic.ini")
    (release / "migrations").symlink_to(REPO / "migrations")
    (release / "mutate.py").write_text(MUTATE, encoding="utf-8")
    (release / "fail.py").write_text(FAIL, encoding="utf-8")
    (release / "destroy.py").write_text(DESTROY, encoding="utf-8")
    (release / "shim.py").write_text(SHIM, encoding="utf-8")
    write_script(
        venv / "bin" / "pyexchange-admin",
        FAKE_ADMIN.format(
            mode=mode_file,
            blocker=blocker,
            python=REPO / ".venv" / "bin" / "python",
            mutate=release / "mutate.py",
            fail=release / "fail.py",
            destroy=release / "destroy.py",
            shim=release / "shim.py",
        ),
    )
    return release


def make_rig(
    root: Path,
    source: Path,
    *,
    previous: str = 'echo "every mailbox has its default folders"',
    live_exists: bool = False,
) -> Rig:
    root.mkdir(parents=True, exist_ok=True)
    checkout, scratch = root / "live-checkout", root / "scratch"
    home, tmp, etc = root / "home", root / "tmp", root / "etc"
    for directory in (checkout, scratch, home, tmp, etc):
        directory.mkdir()
    live = root / "live-data" / "pyexchange.db"
    live.parent.mkdir()
    if live_exists:
        live.write_bytes(b"the live database " + C_BODY.encode())
    env_file = etc / "pyexchange.env"
    env_file.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{live}\n", encoding="utf-8")
    restore_log, modes = root / "restore.log", root / "modes.log"
    litestream = write_script(
        root / "bin" / "litestream",
        f"""\
echo "$*" >> "{restore_log}"
[[ "$1" == restore ]] || exit 2
out=""
while [[ $# -gt 0 ]]; do case "$1" in -o) out="$2"; shift 2;; *) shift;; esac; done
stat -c '%a' "$(dirname "$out")" >> "{modes}"
if [[ -e "{root}/restore-fails" ]]; then echo "{C_ADDRESS}: {C_SUBJECT}" >&2; exit 1; fi
cp "{source}" "$out"
""",
    )
    scope_log = root / "scope.log"
    scope = write_script(
        root / "bin" / "scope",
        f"""\
printf '%s\\n' "$*" >> "{scope_log}"
while [[ $# -gt 0 && "$1" != "--" ]]; do shift; done
shift
exec "$@"
""",
    )
    previous_log = root / "previous.log"
    previous_dir = root / "previous"
    write_script(
        previous_dir / ".venv" / "bin" / "pyexchange-admin",
        f'echo "$PYEXCHANGE_DATABASE_URL $PWD $*" >> "{previous_log}"\n{previous}\n',
    )
    mode_file, blocker = root / "mode", root / "blocker.pid"
    release = stand_in_release(root, mode_file, blocker)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "PYTHONPATH": str(OPS),
        "PYX_OPS_APP_ENV_FILE": str(env_file),
        "PYX_OPS_APP_DIR": str(checkout),
        "PYX_OPS_BACKUP_DIR": str(etc / "backup"),
        "PYX_OPS_LITESTREAM_BIN": str(litestream),
        "PYX_OPS_LITESTREAM_CONFIG": str(etc / "litestream.yml"),
    }
    return Rig(
        root=root,
        source=source,
        release=release,
        previous=previous_dir,
        checkout=checkout,
        live=live,
        scratch=scratch,
        home=home,
        tmp=tmp,
        scope=scope,
        scope_log=scope_log,
        restore_log=restore_log,
        modes=modes,
        previous_log=previous_log,
        blocker=blocker,
        mode_file=mode_file,
        env=env,
    )


def no_canary(text: str) -> bool:
    return not re.search("qzk", text, re.IGNORECASE)


def assert_nothing_of_the_mail_was_shown(rig: Rig, result: Result) -> None:
    """No canary in what the run printed, in the logs of the stand-ins, or in any file it left."""
    assert no_canary(result.out), "a canary was printed on standard output"
    assert no_canary(result.err), "a canary was printed on standard error"
    for path in (rig.scope_log, rig.restore_log, rig.previous_log):
        if path.exists():
            assert no_canary(path.read_text(errors="replace", encoding="utf-8")), path.name
    assert rig.scratch_entries() == []  # (the directory of the copy is gone, whole)
    for path in rig.left_behind():
        assert no_canary(path.read_bytes().decode("latin-1")), f"{path} holds a canary"


def step_lines(out: str) -> dict[str, str]:
    """``{"1": "ok", ..., "P1": "ok"}`` from the ``[ 1] name: ok`` lines."""
    return {
        m.group(1).strip(): m.group(2)
        for m in re.finditer(r"^\[([ P0-9]+)\] .*: (ok|FAILED)$", out, re.MULTILINE)
    }


def digests_of(out: str) -> list[str]:
    return re.findall(r"digest ([0-9a-f]{64})", out)


# =============================================================================================
# the live paths are refused
# =============================================================================================


def test_the_live_database_its_log_and_shared_memory_and_the_live_checkout_are_refused(
    tmp_path: Path,
) -> None:
    rehearsal = module("rehearsal")
    checkout = tmp_path / "live-checkout"
    (checkout / "sub").mkdir(parents=True)
    data = tmp_path / "live-data"
    data.mkdir()
    db = data / "pyexchange.db"
    db.write_bytes(b"live")
    live = rehearsal.Live(db, checkout)
    (tmp_path / "symlink.db").symlink_to(db)
    os.link(db, tmp_path / "hardlink.db")
    (tmp_path / "into-checkout").symlink_to(checkout / "sub")
    refused = [
        db,
        data / "pyexchange.db-wal",  # (not there: refused by name)
        data / "pyexchange.db-shm",
        data / "pyexchange.db-journal",
        tmp_path / "symlink.db",
        tmp_path / "hardlink.db",
        data / ".." / "live-data" / "pyexchange.db",
        data,
        checkout,
        checkout / "sub",
        checkout / "sub" / "new.db",
        tmp_path / "into-checkout" / "copy.db",
    ]
    for path in refused:
        with pytest.raises(rehearsal.RefusedError):
            rehearsal.refuse_live(path, live, "the path")
    for path in (
        tmp_path,
        tmp_path / "scratch",
        tmp_path / "scratch" / "copy.db",
        data.parent / "x",
    ):
        rehearsal.refuse_live(path, live, "the path")  # (others are fine)


@pytest.mark.parametrize(
    "which", ["database", "wal", "shm", "hard link", "symbolic link", "in the checkout"]
)
def test_a_backup_that_is_live_or_under_the_live_checkout_is_refused_and_nothing_is_made(
    tmp_path: Path, old_fixture_world: Path, which: str
) -> None:
    rig = make_rig(tmp_path, old_fixture_world, live_exists=True)
    (rig.live.parent / "pyexchange.db-wal").write_bytes(b"log")
    os.link(rig.live, rig.root / "hard.db")
    (rig.root / "soft.db").symlink_to(rig.live)
    (rig.checkout / "elsewhere.db").write_bytes(old_fixture_world.read_bytes())
    given = {
        "database": rig.live,
        "wal": rig.live.parent / "pyexchange.db-wal",
        "shm": rig.live.parent / "pyexchange.db-shm",
        "hard link": rig.root / "hard.db",
        "symbolic link": rig.root / "soft.db",
        "in the checkout": rig.checkout / "elsewhere.db",
    }[which]
    held = (rig.live.read_bytes(), rig.live.stat().st_mtime_ns)
    result = rig.run("--backup", str(given))
    assert result.code == 3, result.text
    assert result.out.startswith("refused: the backup is ")
    assert not rig.restore_log.exists() and rig.scratch_entries() == []
    assert (rig.live.read_bytes(), rig.live.stat().st_mtime_ns) == held


@pytest.mark.parametrize(
    "where", ["checkout", "inside the checkout", "the live database's directory"]
)
def test_a_scratch_root_in_the_live_checkout_or_where_the_live_database_is_refused(
    tmp_path: Path, old_fixture_world: Path, where: str
) -> None:
    rig = make_rig(tmp_path, old_fixture_world, live_exists=True)
    (rig.checkout / "scratch").mkdir()
    root = {
        "checkout": rig.checkout,
        "inside the checkout": rig.checkout / "scratch",
        "the live database's directory": rig.live.parent,
    }[where]
    argv = rig.argv()
    argv[argv.index("--scratch-root") + 1] = str(root)
    done = subprocess.run(
        argv, cwd=OPS, env=rig.env, capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 3 and "refused: the scratch root is " in done.stdout
    assert not rig.restore_log.exists()
    assert sorted(p.name for p in rig.live.parent.iterdir()) == ["pyexchange.db"]
    assert list((rig.checkout / "scratch").iterdir()) == []


def test_the_run_is_refused_before_anything_is_made_when_it_cannot_be_safe(
    tmp_path: Path, old_fixture_world: Path
) -> None:
    rig = make_rig(tmp_path, old_fixture_world)
    nothing_made = lambda: not rig.restore_log.exists() and rig.scratch_entries() == []  # noqa: E731

    # the live database is not named: it cannot be promised to be left alone
    (rig.root / "etc" / "pyexchange.env").write_text("SOMETHING_ELSE=1\n", encoding="utf-8")
    result = rig.run()
    assert result.code == 3 and "cannot tell which file is the live database" in result.out
    assert nothing_made()
    (rig.root / "etc" / "pyexchange.env").write_text(
        f"PYEXCHANGE_DATABASE_URL=sqlite:///{rig.live}\n", encoding="utf-8"
    )

    # the previous release is the release: its check-folders would prove nothing
    argv = rig.argv()
    argv[argv.index("--previous-dir") + 1] = str(rig.release)
    done = subprocess.run(argv, cwd=OPS, env=rig.env, capture_output=True, text=True, check=False)
    assert done.returncode == 3 and "the same checkout" in done.stdout and nothing_made()

    # a release with no virtual environment of its own
    argv = rig.argv()
    argv[argv.index("--release-dir") + 1] = str(rig.checkout)
    done = subprocess.run(argv, cwd=OPS, env=rig.env, capture_output=True, text=True, check=False)
    assert done.returncode == 3 and "has no .venv/bin/python" in done.stdout and nothing_made()

    # a scratch root that is not there; a backup that is not a database
    argv = rig.argv()
    argv[argv.index("--scratch-root") + 1] = str(rig.root / "nowhere")
    done = subprocess.run(argv, cwd=OPS, env=rig.env, capture_output=True, text=True, check=False)
    assert done.returncode == 3 and "is not a directory" in done.stdout
    junk = rig.root / "junk.db"
    junk.write_bytes(b"this is not a database" * 10)
    result = rig.run("--backup", str(junk))
    assert result.code == 3 and "is not a SQLite database" in result.out and nothing_made()
    log = rig.root / "busy.db"
    log.write_bytes(old_fixture_world.read_bytes())
    log.with_name("busy.db-wal").write_bytes(b"changes")
    result = rig.run("--backup", str(log))
    assert result.code == 3 and "write-ahead log with changes" in result.out and nothing_made()

    # no room: the disk would pass the limit
    result = rig.run("--disk-limit-percent", "0.01")
    assert result.code == 3 and "the disk would pass" in result.out and nothing_made()

    # the capped scope cannot be started
    write_script(rig.scope, "exit 1\n")
    result = rig.run()
    assert result.code == 3 and "the capped scope cannot be started" in result.out
    assert nothing_made()

    # a usage error is argparse's
    done = subprocess.run(
        [sys.executable, "-m", "pyxops.rehearsal"],
        cwd=OPS,
        env=rig.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 2 and "--previous-dir" in done.stderr


# =============================================================================================
# what may be shown: the filter and the counts
# =============================================================================================


def real_lines() -> dict[str, list[str]]:
    """Every line that ``store-blobs``, ``--release-legacy``, ``check-blobs`` and ``unshare-blobs``
    can print, built by the commands' own report classes in all their branches."""
    from sqlalchemy.orm import sessionmaker

    from pyexchangeserver.admin import blobs
    from pyexchangeserver.store import blobstore

    def tally(report: Any, *, dry: bool = False, extras: int = 0, kind: str = "batch") -> Any:
        report.dry_run = dry
        report.converted = {"outbound_message": 2, "item": 17, "attachment": 30}
        report.bytes = {"outbound_message": 8427, "item": 902991, "attachment": 268481}
        report.slices = [
            blobs.SliceStat("item", kind, 17, 17, 902991, 0.139, 0.0, 0.048, 0.0),
            blobs.SliceStat("attachment", "stage", 1, 1, 5, 1.5, 0.0, 0.7, 0.0),
        ]
        report.elapsed = 12.34
        report.blobs_created, report.blobs_shared, report.bytes_written = 24, 23, 1234567
        if extras >= 1:
            report.retried = 2
        if extras >= 2:
            report.changed, report.postponed = 3, 1
        if extras >= 3:
            report.problems = [blobs.Problem("item", 7, "the new form does not join")]
            report.waited_seconds = 30.0
        return report

    lines: dict[str, list[str]] = {
        "store-blobs": [],
        "release-legacy": [],
        "check-blobs": [],
        "unshare-blobs": [],
    }
    for dry in (False, True):
        for extras in range(4):
            backfill = tally(blobs.BackfillReport(dry_run=dry), dry=dry, extras=extras)
            backfill.left = 2 if extras == 3 else 0
            lines["store-blobs"] += backfill.lines()
            release = tally(blobs.ReleaseReport(dry), dry=dry, extras=extras)
            release.left_to_the_relay = 2
            lines["release-legacy"] += release.lines()
            unshare = tally(blobs.UnshareReport(dry), dry=dry, extras=extras)
            unshare.kept, unshare.garbage_deleted, unshare.garbage_bytes = 2, 24, 841746
            unshare.garbage_kept = 1 if extras == 2 else 0
            unshare.reclaimed = extras != 1
            lines["unshare-blobs"] += unshare.lines()
    lines["store-blobs"] += blobs.BackfillReport().lines()  # (nothing to convert)
    lines["release-legacy"] += blobs.ReleaseReport().lines()
    lines["unshare-blobs"] += blobs.UnshareReport().lines()
    compared = blobs.CompareReport()
    compared.compared = {"outbound_message": 2, "item": 17, "attachment": 30}
    compared.bytes = {"outbound_message": 8427, "item": 902991, "attachment": 268481}
    compared.released = {"item": 1}
    compared.unconverted = {"attachment": 4}
    compared.elapsed = 0.04
    lines["check-blobs"] += compared.lines()
    compared.problems = [blobs.Problem("attachment", 3, "joins to other bytes")]
    lines["check-blobs"] += compared.lines()
    references = {"item": 15, "attachment": 30, "outbound_message": 2}
    found_in = {  # (the tables that ``blobstore.audit`` names for each code)
        "refs_too_high": ("blob",),
        "refs_too_low": ("blob",),
        "dangling_reference": ("item", "attachment", "outbound_message"),
        "blob_without_data": ("blob",),
        "data_without_blob": ("blob_data",),
        "size_mismatch": ("blob",),
        "hash_mismatch": ("blob",),
        "mime_len_mismatch": ("item", "outbound_message"),
        "body_without_head": ("item", "outbound_message"),
        "empty_body_blob": ("item", "outbound_message"),
        "schema_missing": ("schema",),
        "trigger_missing": ("trigger",),
        "trigger_changed": ("trigger",),
    }
    assert set(found_in) == set(blobstore._EXPLAIN)  # (a code the audit gains is a form to learn)
    names = {"schema": ("blob", "item.mime_head"), "trigger": ("blob_identity", "item_ref_ins")}
    findings = tuple(
        blobstore.Finding(code, table, 2 if table in names else 3, names.get(table, (1, 2, 3)))
        for code, tables in found_in.items()
        for table in tables
    ) + (blobstore.Finding("blob_without_data", "blob", 12, tuple(range(10))),)
    for deep in (False, True):
        for found in ((), findings):
            report = blobstore.AuditReport(deep, 24, 841746, references, 1, 9, 24, found)
            lines["check-blobs"] += report.lines()
    lines["check-blobs"] += blobstore.AuditReport(False, 0, 0, {}, 0, 0, 0, ()).lines()
    # the disk wait, said on standard error
    said: list[str] = []
    readings = iter([(100, 90, 10), (100, 10, 90)])
    hooks = blobs.Hooks(
        say=said.append, disk_usage=lambda _path: next(readings), sleep=lambda _seconds: None
    )
    engines = blobs.Engines(sessionmaker(), sessionmaker(), Path("/tmp/x.db"), "")
    blobs.wait_for_disk(engines, hooks, blobs.Tally())
    assert said and said[0].startswith("waiting: the disk is ")
    for key in ("store-blobs", "release-legacy", "unshare-blobs"):  # (check-blobs only reads)
        lines[key] += said
    return lines


def unknown_lines(forms: Any, lines: list[str]) -> list[str]:
    """The lines of ``lines`` that none of ``forms`` accepts."""
    flt = module("rehearsal_filter")
    found = []
    for line in lines:
        probe = flt.LineFilter(forms)
        probe.feed(line)
        if probe.withheld:
            found.append(line)
    return found


def test_every_line_the_commands_can_print_is_of_a_form_the_filter_knows() -> None:
    """The filter lets through only forms it knows; this is what keeps the list in step with the
    commands: the commands' own report classes, in all their branches, build the lines."""
    flt = module("rehearsal_filter")
    printed = real_lines()
    for command, forms in (
        ("store-blobs", flt.STORE_BLOBS),
        ("release-legacy", flt.RELEASE_LEGACY),
        ("check-blobs", flt.CHECK_BLOBS),
        ("unshare-blobs", flt.UNSHARE_BLOBS),
    ):
        assert len(printed[command]) > 20, command
        assert unknown_lines(forms, printed[command]) == [], command


@pytest.mark.no_blob_audit(
    reason="damages copies of the database on purpose (a.db: a body and a length under no head), "
    "to see check_backup refuse each"
)
def test_the_refusals_of_the_release_that_name_no_path_are_known_and_the_others_are_not(
    tmp_path: Path, old_fixture_world: Path
) -> None:
    from blob_schema_support import add_item, make_db, seed_world
    from pyexchangeserver.admin import blobs
    from pyexchangeserver.store import blobstore, session_scope

    flt = module("rehearsal_filter")
    live = make_db(tmp_path, "live.db")
    with session_scope(live.factory) as session:
        world = seed_world(session)
        body = blobstore.put(session, b"x" * 50)
        add_item(
            session,
            world,
            mime_head=b"A: b\r\n\r\n",
            mime_body_id=body,
            mime_len=58,
            mime_blob_legacy=b"A: b\r\n\r\n" + b"x" * 50,
        )
    live.engine.dispose()

    def backup(name: str, *changes: str) -> Path:
        path = tmp_path / name
        shutil.copyfile(live.path, path)
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as con:
            con.execute("PRAGMA foreign_keys=OFF")
            for change in changes:
                con.execute(change)
        return path  # (closed: a copy with no log beside it)

    before_the_blob_store = tmp_path / "c.db"
    shutil.copyfile(old_fixture_world, before_the_blob_store)  # (the database the live box has now)
    nothing_in_it = tmp_path / "d.db"
    with contextlib.closing(sqlite3.connect(nothing_in_it)) as con:
        con.execute("CREATE TABLE unrelated (a)")
        con.commit()
    reasons: dict[str, list[str]] = {
        "older": blobs.check_backup(live.url, backup("a.db", "UPDATE item SET mime_head = NULL")),
        "bytes": blobs.check_backup(live.url, backup("b.db", "UPDATE item SET mime_blob = NULL")),
        "no column": blobs.check_backup(live.url, before_the_blob_store),
        "no table": blobs.check_backup(live.url, nothing_in_it),
        "absent": blobs.check_backup(live.url, tmp_path / "absent.db"),
        "itself": blobs.check_backup(live.url, live.path),
    }
    for kind in ("older", "bytes", "no column", "no table"):
        assert reasons[kind], kind
        lines = [f"refused: {reason}" for reason in reasons[kind]]
        assert unknown_lines(flt.RELEASE_LEGACY, lines) == [], (kind, lines)
    for kind in ("absent", "itself"):  # (these name a path: they are counted, not shown)
        lines = [f"refused: {reason}" for reason in reasons[kind]]
        assert lines and unknown_lines(flt.RELEASE_LEGACY, lines) == lines, kind


@pytest.mark.parametrize(
    "command",
    ["store-blobs", "release-legacy", "check-blobs", "unshare-blobs", "check-folders", "alembic"],
)
def test_a_line_of_no_known_form_is_counted_and_not_shown(command: str) -> None:
    flt = module("rehearsal_filter")
    forms = {
        "store-blobs": flt.STORE_BLOBS,
        "release-legacy": flt.RELEASE_LEGACY,
        "check-blobs": flt.CHECK_BLOBS,
        "unshare-blobs": flt.UNSHARE_BLOBS,
        "check-folders": flt.CHECK_FOLDERS,
        "alembic": flt.ALEMBIC,
    }[command]
    hostile = [
        f"{C_ADDRESS}: Inbox is missing; Calendar is duplicated",
        f"Subject: {C_SUBJECT}",
        "Traceback (most recent call last):",
        '  File "/x/y.py", line 1, in <module>',
        "sqlalchemy.exc.IntegrityError: (sqlite3.IntegrityError) NOT NULL constraint failed: "
        + C_FILENAME,
        "[SQL: UPDATE item SET subject=? WHERE item.id = ?]",
        f"[parameters: ('{C_SUBJECT}', b'{C_HEADER}', 7)]",
        f"  item: 17 rows converted, 902,991 bytes in 1 slices {C_BODY}",  # (known, and more)
        f"{C_BODY}  item: 17 rows converted, 902,991 bytes in 1 slices",
        "item: 17 rows converted, 902,991 bytes in 1 slices",  # (the form has two spaces)
        "ok: every converted row was joined again and is its legacy bytes " + C_HEADER,
        "x" * 100_000,
        "\x00\x01 binary \ufffd",
        "",
    ]
    held = flt.LineFilter(forms)
    for line in hostile:
        held.feed(line)
    assert held.shown == [] and held.withheld == len(hostile)


def test_the_text_after_the_figures_of_a_known_line_is_dropped() -> None:
    flt = module("rehearsal_filter")
    check = flt.LineFilter(flt.CHECK_BLOBS)
    check.feed(
        f"VIOLATION refs_too_low (blob): 3 -- ids 4, 5, 6. {C_SUBJECT} counts fewer references"
    )
    check.feed(
        f"VIOLATION hash_mismatch (blob): 12 -- ids 1, 2, 3, 4, 5, 6, 7, 8, 9, 10 and 2 more. "
        f"{C_BODY}"
    )
    check.feed(f"MISMATCH attachment 3: joins to {C_BODY}")
    check.feed(
        f"VIOLATION refs_too_low (blob): 3 -- ids {C_HEADER}, 5. text"
    )  # (an id that is no id)
    assert check.shown == [
        "VIOLATION refs_too_low (blob): 3 -- ids 4, 5, 6",
        "VIOLATION hash_mismatch (blob): 12 -- ids 1, 2, 3, 4, 5, 6, 7, 8, 9, 10 and 2 more",
        "MISMATCH attachment 3 (the reason is withheld)",
    ]
    assert check.withheld == 1
    store = flt.LineFilter(flt.STORE_BLOBS)
    store.feed(f"MISMATCH item 7: {C_SUBJECT} is not its legacy bytes")
    assert store.shown == ["MISMATCH item 7 (the reason is withheld)"]


def test_a_violation_is_shown_only_for_a_code_a_table_and_ids_that_the_check_knows() -> None:
    flt = module("rehearsal_filter")
    check = flt.LineFilter(flt.CHECK_BLOBS)
    for line in (
        "VIOLATION a_new_kind (blob): 3 -- ids 4, 5, 6. text",  # (a code it has not met)
        f"VIOLATION refs_too_low ({C_ADDRESS}): 3 -- ids 4. text",  # (a table that is no table)
        "VIOLATION refs_too_low (mailbox): 3 -- ids 4. text",
        "VIOLATION refs_too_low (blob): 3 -- ids blob_identity. text",  # (names under rows' table)
        "VIOLATION trigger_missing (trigger): 1 -- ids 4. text",  # (a number under names' table)
        "VIOLATION trigger_missing (trigger): 1 -- ids Capital. text",
        "VIOLATION trigger_missing (trigger): 1 -- ids two words. text",
    ):
        check.feed(line)
    assert check.shown == [] and check.withheld == 7


def test_a_command_that_prints_more_than_a_report_has_lines_is_cut() -> None:
    flt = module("rehearsal_filter")
    flood = flt.LineFilter(flt.CHECK_FOLDERS, limit=3)
    for _ in range(10):
        flood.feed("every mailbox has its default folders")
    assert len(flood.shown) == 3 and flood.elided == 7 and flood.withheld == 0


COUNTS_ACCEPTED = [
    "{}",
    '{"a": 1}',
    '{"a": {"b": 2, "c": {"d": 3}}, "e": 0}',
    '{"messages_by_shape": {"top.obsolete_syntax": 3, "nested.stray_line": 1}}',
    '{"digest": "' + "ab" * 32 + '", "rows": {"item": 12}}',
]
COUNTS_REFUSED = [
    "[1, 2]",
    "3",
    '"text"',
    "null",
    '{"a": "text"}',
    f'{{"a": "{C_SUBJECT}"}}',
    '{"a": 1.5}',
    '{"a": 1e3}',
    '{"a": true}',
    '{"a": null}',
    '{"a": [1]}',
    '{"A": 1}',
    '{"a b": 1}',
    f'{{"{C_HEADER}": 1}}',
    f'{{"{C_ADDRESS}": 1}}',
    '{"x": {"digest": "not a digest"}}',
    '{"digest": "' + "AB" * 32 + '"}',
    '{"other": "' + "ab" * 32 + '"}',  # (a digest is a digest only under its own name)
    '{"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}}',
    '{"a": NaN}',
    '{"a": Infinity}',
    '{"a": 1}\n{"b": 2}',
    f"Subject: {C_SUBJECT}",
    "",
    "{" * 2000,
]


@pytest.mark.parametrize("text", COUNTS_ACCEPTED)
def test_a_document_of_counts_is_accepted(text: str) -> None:
    assert module("rehearsal_filter").parse_counts(text) == json.loads(text)


@pytest.mark.parametrize("text", COUNTS_REFUSED)
def test_anything_but_a_document_of_counts_is_refused(text: str) -> None:
    assert module("rehearsal_filter").parse_counts(text) is None


def test_a_document_of_counts_is_shown_flattened() -> None:
    flt = module("rehearsal_filter")
    document = {"a": {"b": 1, "c": {"d": 2}}, "e": 3}
    assert flt.flatten(document) == [("a.b", 1), ("a.c.d", 2), ("e", 3)]


def test_the_probes_are_the_four_the_brief_names_and_a_probe_can_be_added() -> None:
    rehearsal = module("rehearsal")
    names = {p.name: p for p in rehearsal.PROBES}
    assert set(names) == {"sharing", "q4-item-body", "q7-files-in-bodies", "header-shapes"}
    assert names["sharing"].after == 7  # (it needs the new form)
    assert all(names[n].after == 11 for n in names if n != "sharing")
    assert names["header-shapes"].argv == ("-m", "pyexchangeserver.admin.header_shapes", "{db}")
    probe = rehearsal.parse_probe_option("tnef=pyexchangeserver.admin.tnef_probe")
    assert probe.argv == ("-m", "pyexchangeserver.admin.tnef_probe", "{db}")
    assert probe.after == rehearsal.LAST_STEP
    for bad in ("nothing", "=module", "Upper=module", "x=not a module", "x=a;b", "x="):
        with pytest.raises(argparse_error()):
            rehearsal.parse_probe_option(bad)


def argparse_error() -> type[Exception]:
    import argparse

    return argparse.ArgumentTypeError


def canned_rehearsal(tmp_path: Path, document: str, code: int = 0) -> Any:
    """A rehearsal whose commands print ``document`` and exit ``code``, to put probes to."""
    import io

    from pyxops.common import Secrets, Settings

    rehearsal = module("rehearsal")

    class Canned(rehearsal.StepRunner):
        def run(self, argv: Any, **kwargs: Any) -> Any:
            return rehearsal.Ran(code, [], 0, 0, document)

    plan = rehearsal.Plan(
        release=tmp_path,
        previous=tmp_path,
        scratch_root=tmp_path,
        backup=None,
        scope=(),
        timeout=1.0,
        probes=(),
        disk_limit=99.0,
    )
    return rehearsal.Rehearsal(
        plan,
        Settings(),
        Secrets(),
        rehearsal.Live(None, tmp_path),
        Canned(()),
        lambda *a, **k: Completed(0, "", ""),
        tmp_path,
        io.StringIO(),
    )


def test_a_probe_whose_output_is_counts_is_shown_and_any_other_is_not(tmp_path: Path) -> None:
    rehearsal = module("rehearsal")
    probe = rehearsal.Probe("p", "what it asks", ("-m", "m", "{db}"), 11)
    good = canned_rehearsal(tmp_path, '{"a": {"b": 2}, "c": 3}\n').probe(probe)
    assert good.ok and good.lines == ["a.b = 2", "c = 3"]
    for text in COUNTS_REFUSED:
        bad = canned_rehearsal(tmp_path, text).probe(probe)
        assert not bad.ok and no_canary(bad.headline + "".join(bad.lines)), text
        assert "not one document of counts" in bad.headline
    failed = canned_rehearsal(tmp_path, '{"a": 1}', code=3).probe(probe)
    assert not failed.ok and "exit status 3" in failed.headline and failed.lines == []


# =============================================================================================
# the dumps, the log, the runner
# =============================================================================================


def test_two_dumps_are_compared_row_by_row_and_a_difference_is_named_by_table_and_id(
    tmp_path: Path,
) -> None:
    rehearsal = module("rehearsal")
    rows = [
        ("attachment", 1, 3, "a"),
        ("attachment", 2, 0, "b"),
        ("item", 1, 5, "c"),
        ("item", 3, 9, "d"),
    ]

    def dump(name: str, items: list[tuple[str, int, int, str]]) -> Path:
        path = tmp_path / name
        path.write_text(
            "".join(
                f"{t}\t{i}\t{n}\t{hashlib.sha256(d.encode()).hexdigest()}\n" for t, i, n, d in items
            ),
            encoding="utf-8",
        )
        return path

    before = dump("before", rows)
    same = rehearsal.compare_dumps(before, dump("same", rows))
    assert same.equal and same.rows_before == same.rows_after == 4 and same.differing == 0

    one_byte = [("item", 1, 5, "c-changed") if r[:2] == ("item", 1) else r for r in rows]
    changed = rehearsal.compare_dumps(before, dump("changed", one_byte))
    assert not changed.equal and changed.differing == 1
    table, row_id, was, was_digest, now, now_digest = changed.changed[0]
    assert (table, row_id, was, now) == ("item", 1, "5", "5") and was_digest != now_digest
    assert len(was_digest) == 12  # (a short digest and nothing of the bytes)

    gone = rehearsal.compare_dumps(before, dump("gone", rows[:2] + rows[3:]))
    assert gone.missing == [("item", 1)] and gone.differing == 1
    extra = rehearsal.compare_dumps(before, dump("extra", [*rows, ("item", 4, 1, "e")]))
    assert extra.extra == [("item", 4)] and extra.differing == 1
    swapped = rehearsal.compare_dumps(before, dump("swapped", [rows[0], rows[2], rows[1], rows[3]]))
    assert not swapped.equal  # (the order is part of a dump)
    empty = rehearsal.compare_dumps(before, dump("empty", []))
    assert len(empty.missing) == 4


def test_the_log_a_step_wrote_is_counted_even_when_sqlite_would_have_restarted_it(
    tmp_path: Path,
) -> None:
    """The size of the ``-wal`` after a step says how much it held at most, not how much it wrote:
    SQLite checkpoints as it goes and starts the log again. The tap keeps a reader open so that it
    cannot, and the frames are all there to be counted."""
    rehearsal = module("rehearsal")
    database = tmp_path / "t.db"
    with contextlib.closing(sqlite3.connect(database, isolation_level=None)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v BLOB)")
    writer = (
        "import sqlite3, sys, os\n"
        "con = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "for n in range(300):\n"
        "    con.execute('INSERT INTO t (v) VALUES (?)', (os.urandom(20000),))\n"
        "con.close()\n"
    )
    written_by_the_step = 300 * 20000

    def step() -> None:
        subprocess.run([sys.executable, "-c", writer, str(database)], check=True)

    step()  # (without the tap nothing of it is left to count once the writer has gone)
    assert rehearsal.wal_written(database) == 0
    with rehearsal.WalTap(database) as tap:
        step()
        tap.finish()
    assert tap.written is not None and tap.written >= written_by_the_step
    assert tap.written < 3 * written_by_the_step
    assert rehearsal.wal_written(database) == 0  # (after the step the log is checkpointed away)
    assert tap.connection is None


def test_a_missing_short_or_foreign_log_counts_no_frames(tmp_path: Path) -> None:
    rehearsal = module("rehearsal")
    database = tmp_path / "t.db"
    assert rehearsal.wal_written(database) == 0  # (no log)
    database.with_name("t.db-wal").write_bytes(b"short")
    assert rehearsal.wal_written(database) == 0
    database.with_name("t.db-wal").write_bytes(b"x" * 32 + b"\x00" * 100)
    assert rehearsal.wal_written(database) == 0  # (a page size that leaves no room for a frame)


def test_the_runner_shows_known_lines_and_counts_the_rest_whatever_they_hold(
    tmp_path: Path,
) -> None:
    rehearsal = module("rehearsal")
    flt = module("rehearsal_filter")
    script = write_script(
        tmp_path / "noisy",
        "echo 'every mailbox has its default folders'\n"
        f"echo '{C_ADDRESS}: Inbox is missing'\n"
        f"echo 'Traceback ... {C_SUBJECT}' >&2\n"
        "printf '\\xff\\xfe binary \\n'\n"
        "head -c 200000 /dev/zero | tr '\\0' 'x'; echo\n"
        "printf 'no newline at the end'\n"
        "exit 3\n",
    )
    runner = rehearsal.StepRunner(())
    ran = runner.run(
        [str(script)],
        env={"PATH": os.environ["PATH"]},
        cwd=tmp_path,
        timeout=30,
        forms=flt.CHECK_FOLDERS,
    )
    assert ran.code == 3 and not ran.ok
    assert ran.shown == ["every mailbox has its default folders"]
    # the address line, the traceback, the binary line, the last line with no end, the long line
    assert ran.withheld == 5 and no_canary("".join(ran.shown))
    assert ran.document == "" and not ran.timed_out and runner.child is None


def test_the_runner_keeps_a_document_apart_from_the_lines(tmp_path: Path) -> None:
    rehearsal = module("rehearsal")
    flt = module("rehearsal_filter")
    script = write_script(
        tmp_path / "doc", "echo '{\"a\": 1}'\necho 'rehearsal_worker: KeyError' >&2\n"
    )
    ran = rehearsal.StepRunner(()).run(
        [str(script)], env={}, cwd=tmp_path, timeout=30, forms=flt.WORKER_ERROR, document=True
    )
    assert ran.ok and ran.document == '{"a": 1}\n' and ran.shown == ["rehearsal_worker: KeyError"]
    huge = write_script(tmp_path / "huge", "head -c 3000000 /dev/zero | tr '\\0' 'x'\n")
    ran = rehearsal.StepRunner(()).run(
        [str(huge)], env={}, cwd=tmp_path, timeout=60, forms=(), document=True
    )
    assert ran.document == "" and ran.withheld >= 1  # (too long to be a document: none is kept)


def test_a_step_that_outlives_its_time_is_stopped_with_everything_it_started(
    tmp_path: Path,
) -> None:
    rehearsal = module("rehearsal")
    pids = tmp_path / "pids"
    script = write_script(tmp_path / "hang", f'sleep 300 &\necho $! > "{pids}"\nwait\n')
    runner = rehearsal.StepRunner(())
    began = time.monotonic()
    ran = runner.run(
        [str(script)], env={"PATH": os.environ["PATH"]}, cwd=tmp_path, timeout=1.5, forms=()
    )
    assert ran.timed_out and ran.code == 124 and not ran.ok
    assert time.monotonic() - began < 30
    assert gone_soon(int(pids.read_text(encoding="utf-8"))), (
        "the process the step started is still running"
    )


def gone_soon(pid: int, seconds: float = 10.0) -> bool:
    """Whether the process is gone within a while (a zombie nothing has reaped yet is gone too)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            state = (
                Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
            )
        except (FileNotFoundError, ProcessLookupError):
            return True
        if state in ("Z", "X"):
            return True
        time.sleep(0.1)
    return False


def test_a_command_that_is_not_there_is_127_and_the_scope_is_put_in_front(tmp_path: Path) -> None:
    rehearsal = module("rehearsal")
    missing = rehearsal.StepRunner(()).run(
        ["/no/such/command"], env={}, cwd=tmp_path, timeout=5, forms=()
    )
    assert missing.code == 127
    log = tmp_path / "scope.log"
    scope = write_script(tmp_path / "scope", f'echo "$@" >> "{log}"\nshift 2\nexec "$@"\n')
    ran = rehearsal.StepRunner((str(scope), "--cap", "--")).run(
        ["/bin/echo", "hi"], env={}, cwd=tmp_path, timeout=5, forms=()
    )
    assert ran.ok and log.read_text(encoding="utf-8").strip() == "--cap -- /bin/echo hi"


def test_the_default_scope_is_the_capped_one_the_rules_name() -> None:
    rehearsal = module("rehearsal")
    assert rehearsal.DEFAULT_SCOPE == (
        "systemd-run --user --scope --quiet -p MemoryMax=2G -p MemorySwapMax=1G --"
    )
    parser = rehearsal.build_parser()
    assert parser.get_default("scope_command") == rehearsal.DEFAULT_SCOPE


def test_the_default_scope_really_starts_a_capped_scope_where_there_is_a_user_manager() -> None:
    rehearsal = module("rehearsal")
    scope = rehearsal.DEFAULT_SCOPE.split()
    try:
        done = subprocess.run([*scope, "true"], capture_output=True, text=True, check=False)
    except OSError:
        pytest.skip("no systemd-run on this machine")
    if done.returncode != 0:
        pytest.skip("no systemd user manager on this machine")
    ran = rehearsal.StepRunner(tuple(scope)).run(
        ["cat", "/proc/self/cgroup"],
        env=os.environ,
        cwd=Path("/"),
        timeout=30,
        forms=(),
        document=True,
    )
    assert ran.ok and "run-" in ran.document and ".scope" in ran.document


def test_the_rehearsal_modules_import_from_an_install_directory_alone(tmp_path: Path) -> None:
    """``install.sh`` copies every ``pyxops/*.py``; the tooling's Python has boto3 and no more."""
    lib = tmp_path / "lib"
    shutil.copytree(OPS / "pyxops", lib / "pyxops", ignore=shutil.ignore_patterns("__pycache__"))
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys, importlib; sys.path.insert(0, sys.argv[1]); "
            "[importlib.import_module('pyxops.' + m) for m in sys.argv[2:]]; "
            "assert 'sqlalchemy' not in sys.modules and 'pyexchangeserver' not in sys.modules; "
            "print('ok')",
            str(lib),
            "rehearsal",
            "rehearsal_filter",
            "rehearsal_worker",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.stdout.strip() == "ok", done.stderr


# =============================================================================================
# the worker: the dumps, the probes, the engine that hides its parameters
# =============================================================================================


def test_the_engine_the_worker_makes_hides_every_bound_parameter(tmp_path: Path) -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import StatementError

    worker = module("rehearsal_worker")
    database = tmp_path / "t.db"
    sqlite3.connect(database).close()
    hidden = worker.read_engine(database)
    plain = create_engine(f"sqlite:///{database}")  # (what the application's engines are)
    statement = text("SELECT * FROM no_such_table WHERE v = :v")
    try:
        assert hidden.hide_parameters is True
        with pytest.raises(StatementError) as caught, hidden.connect() as connection:
            connection.execute(statement, {"v": C_SUBJECT})
        assert C_SUBJECT not in str(caught.value) and "hide_parameters" in str(caught.value)
        with pytest.raises(StatementError) as shown, plain.connect() as connection:
            connection.execute(statement, {"v": C_SUBJECT})
        assert C_SUBJECT in str(shown.value)  # (so the engine above is what keeps it out)
        with (
            pytest.raises(Exception, match="attempt to write a readonly database"),
            hidden.connect() as connection,
        ):  # (and it cannot write)
            connection.exec_driver_sql("CREATE TABLE t (a)")
    finally:
        hidden.dispose()
        plain.dispose()


def test_no_engine_is_made_by_the_rehearsal_that_does_not_hide_its_parameters() -> None:
    """Every engine the rehearsal's modules make is made with ``hide_parameters=True``: read from
    the sources, so that an engine added later cannot slip by (the application's own factories,
    which show parameters, are not used at all)."""
    import ast

    found = 0
    for name in ("rehearsal.py", "rehearsal_filter.py", "rehearsal_worker.py"):
        tree = ast.parse((OPS / "pyxops" / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            called = (
                function.id if isinstance(function, ast.Name) else getattr(function, "attr", "")
            )
            assert called not in ("create_db_engine", "create_read_only_engine"), (
                name,
                node.lineno,
            )
            if called == "create_engine":
                found += 1
                hidden = [
                    k.value
                    for k in node.keywords
                    if k.arg == "hide_parameters" and isinstance(k.value, ast.Constant)
                ]
                assert [h.value for h in hidden] == [True], (name, node.lineno)
    assert (
        found >= 1
    )  # (the worker's one: the test would pass for nothing if it were not looked at)


def test_a_worker_that_fails_says_the_name_of_the_exception_and_nothing_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = module("rehearsal_worker")
    assert worker.main(["integrity", str(tmp_path / f"{C_SUBJECT}.db")]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "rehearsal_worker: OperationalError\n"


def test_the_integrity_check_says_how_many_problems_and_not_which(
    tmp_path: Path, old_fixture_world: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = module("rehearsal_worker")
    sound = tmp_path / "sound.db"
    shutil.copyfile(old_fixture_world, sound)
    assert worker.main(["integrity", str(sound)]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["problems"] == 0 and document["pages"] > 100 and document["page_size"] == 4096
    # a file that opens and is wrong (an index whose pages nothing refers to): how many, not which
    orphaned = tmp_path / "orphaned.db"
    shutil.copyfile(old_fixture_world, orphaned)
    with contextlib.closing(sqlite3.connect(orphaned, isolation_level=None)) as con:
        con.execute("PRAGMA writable_schema=ON")
        con.execute("DELETE FROM sqlite_master WHERE type='index' AND name='ix_item_conversation'")
    assert worker.main(["integrity", str(orphaned)]) == 0
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert document["problems"] > 0 and "never used" not in captured.out
    assert set(document) == {"problems", "pages", "page_size", "freelist_pages"}
    # a file that does not open as a database: the name of what was raised, and a failure
    damaged = tmp_path / "damaged.db"
    data = bytearray(old_fixture_world.read_bytes())
    for offset in range(4096 * 3, 4096 * 3 + 200):
        data[offset] = 0xFF
    damaged.write_bytes(data)
    assert worker.main(["integrity", str(damaged)]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "rehearsal_worker: DatabaseError\n"


def table_digests(database: Path) -> list[str]:
    """What the dump should hold for a database that is not migrated, worked out with plain SQL."""
    lines = []
    with contextlib.closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as con:
        for table, column in (
            ("attachment", "content"),
            ("item", "mime_blob"),
            ("outbound_message", "mime_blob"),
        ):
            for row_id, value in con.execute(f"SELECT id, {column} FROM {table} ORDER BY id"):
                if value is None:
                    lines.append(f"{table}\t{row_id}\t-\t-")
                else:
                    lines.append(
                        f"{table}\t{row_id}\t{len(value)}\t{hashlib.sha256(value).hexdigest()}"
                    )
    return lines


def test_the_dump_of_a_copy_that_is_not_migrated_is_what_the_previous_release_reads(
    tmp_path: Path, old_fixture_world: Path
) -> None:
    worker = module("rehearsal_worker")
    copy = tmp_path / "c.db"
    shutil.copyfile(old_fixture_world, copy)
    with contextlib.closing(sqlite3.connect(copy, isolation_level=None)) as con:
        con.execute("UPDATE item SET mime_blob = NULL WHERE id = (SELECT max(id) FROM item)")
        con.execute(
            "UPDATE attachment SET content = x'' WHERE id = (SELECT min(id) FROM attachment)"
        )
    expected = table_digests(copy)
    out = tmp_path / "dump.tsv"
    document = worker.dump(copy, out, "auto")  # (no blob store in it: the old columns)
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines == expected
    assert any(line.endswith("\t-\t-") for line in lines)  # a row that holds no bytes
    assert any("\t0\t" + hashlib.sha256(b"").hexdigest() in line for line in lines)  # an empty file
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert document["digest"] == hashlib.sha256(out.read_bytes()).hexdigest()
    assert document["rows"] == {"attachment": 30, "item": 17, "outbound_message": 2}
    assert document["without_bytes"] == 1
    assert document["bytes"]["item"] == sum(
        int(line.split("\t")[2])
        for line in lines
        if line.startswith("item\t") and "\t-\t" not in line
    )
    assert worker.dump(copy, tmp_path / "again.tsv", "legacy") == document  # (the same reading)


def test_the_dump_by_the_code_joins_a_row_in_the_new_form_and_reads_a_row_in_the_old(
    tmp_path: Path,
) -> None:
    from blob_schema_support import add_attachment, add_item, add_outbound, make_db, seed_world
    from pyexchangeserver.store import blobstore, session_scope

    worker = module("rehearsal_worker")
    db = make_db(tmp_path)
    whole = b"From: a@b\r\nSubject: s\r\n\r\n" + bytes(range(256)) * 20  # the whole message
    head, body = whole[:26], whole[26:]
    old_message = b"A: b\r\n\r\nold form"
    with session_scope(db.factory) as session:
        world = seed_world(session)
        new = add_item(
            session,
            world,
            mime_head=head,
            mime_body_id=blobstore.put(session, body),
            mime_len=len(whole),
        )
        add_item(session, world, mime_blob_legacy=old_message)
        add_item(session, world, subject="a contact: no message at all")
        add_item(session, world, mime_head=b"", mime_len=0)  # (an empty message, new form)
        add_attachment(session, new, blob_id=blobstore.put(session, b"a file" * 1000))
        add_attachment(session, new, content_legacy=b"an old file")
        add_outbound(session, mime_head=b"", mime_len=0)  # (a settled send)
        add_outbound(session, mime_blob_legacy=b"queued before")
    db.engine.dispose()

    def digest(data: bytes) -> str:
        return f"{len(data)}\t{hashlib.sha256(data).hexdigest()}"

    out = tmp_path / "dump.tsv"
    document = worker.dump(db.path, out, "auto")  # (the blob store is there: the code's reading)
    assert out.read_text(encoding="utf-8").splitlines() == [
        f"attachment\t1\t{digest(b'a file' * 1000)}",
        f"attachment\t2\t{digest(b'an old file')}",
        f"item\t1\t{digest(whole)}",
        f"item\t2\t{digest(old_message)}",
        "item\t3\t-\t-",
        f"item\t4\t{digest(b'')}",
        f"outbound_message\t1\t{digest(b'')}",
        f"outbound_message\t2\t{digest(b'queued before')}",
    ]
    assert document["without_bytes"] == 1
    assert worker.dump(db.path, tmp_path / "again.tsv", "code") == document
    # the old columns alone are not what the code reads once rows are in the new form
    assert worker.dump(db.path, tmp_path / "old.tsv", "legacy")["digest"] != document["digest"]


def test_question_4_counts_the_bodies_over_256_kib_in_buckets_by_their_bytes(
    tmp_path: Path,
) -> None:
    from blob_schema_support import add_item, make_db, seed_world
    from pyexchangeserver.store import session_scope

    worker = module("rehearsal_worker")
    db = make_db(tmp_path)
    bodies = [
        None,
        "a" * 100,
        "a" * 262144,  # (exactly 256 KiB is not over)
        "a" * 262145,
        "a" * 524288,  # (the upper bound of a bucket belongs to it)
        "a" * 524289,
        "é" * 150000,  # (300,000 bytes in 150,000 characters)
    ]
    with session_scope(db.factory) as session:
        world = seed_world(session)
        for body in bodies:
            add_item(session, world, body=body)
    db.engine.dispose()
    document = worker.q4(db.path)
    sizes = [len(b.encode()) for b in bodies if b is not None]
    assert document["item_body"] == {"rows": 6, "bytes": sum(sizes)}
    over = [n for n in sizes if n > 262144]
    assert document["over_256k"] == {"rows": 4, "bytes": sum(over)}
    assert document["buckets"]["256k_512k"] == {"rows": 3, "bytes": 262145 + 524288 + 300000}
    assert document["buckets"]["512k_1m"] == {"rows": 1, "bytes": 524289}
    assert all(document["buckets"][b] == {"rows": 0, "bytes": 0} for b in ("1m_2m", "over_16m"))
    assert module("rehearsal_filter").parse_counts(json.dumps(document)) == document


def test_question_4_buckets_cover_every_size_over_256_kib_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The buckets are the same code at every size; checked at small edges, with every size from one
    below the first edge to one above the last."""
    from blob_schema_support import add_item, make_db, seed_world
    from pyexchangeserver.store import session_scope

    worker = module("rehearsal_worker")
    monkeypatch.setattr(worker, "Q4_BUCKETS", (("a", 10, 20), ("b", 20, 40), ("c", 40, None)))
    db = make_db(tmp_path)
    sizes = [9, 10, 11, 19, 20, 21, 39, 40, 41, 1000]
    with session_scope(db.factory) as session:
        world = seed_world(session)
        for n in sizes:
            add_item(session, world, body="x" * n)
    db.engine.dispose()
    buckets = worker.q4(db.path)["buckets"]
    assert {k: v["rows"] for k, v in buckets.items()} == {"a": 3, "b": 3, "c": 2}
    assert sum(v["bytes"] for v in buckets.values()) == sum(n for n in sizes if n > 10)


def test_question_7_counts_the_files_that_messages_hold_in_their_bodies(tmp_path: Path) -> None:
    from blob_schema_support import add_attachment, add_item, make_db, seed_world
    from pyexchangeserver.store import blobstore, session_scope

    worker = module("rehearsal_worker")
    db = make_db(tmp_path)
    with session_scope(db.factory) as session:
        world = seed_world(session)
        old = add_item(session, world, mime_blob_legacy=b"m" * 1000)
        add_attachment(session, old, content_legacy=b"f" * 300)
        add_attachment(session, old, content_legacy=b"f" * 200)
        new = add_item(
            session,
            world,
            mime_head=b"h" * 50,
            mime_body_id=blobstore.put(session, b"b" * 500),
            mime_len=550,
        )
        add_attachment(session, new, blob_id=blobstore.put(session, b"g" * 400))
        contact = add_item(session, world, subject="no message")
        add_attachment(session, contact, content_legacy=b"p" * 70)  # (a file, and no message)
    db.engine.dispose()
    document = worker.q7(db.path)
    assert document["messages"] == {"rows": 2, "bytes": 1550}
    assert document["attachments"] == {"rows": 4, "bytes": 970}
    assert document["attachments_in_messages"] == {"rows": 3, "bytes": 900}
    assert document["saving_per_mille"] == 1000 * 900 // (1550 + 970)


def test_question_7_reads_a_copy_that_is_not_migrated_too(old_fixture_world: Path) -> None:
    document = module("rehearsal_worker").q7(old_fixture_world)
    assert document["messages"] == {"rows": 17, "bytes": 902991}
    assert document["attachments_in_messages"]["rows"] == 30
    assert 0 < document["saving_per_mille"] < 1000


def test_the_sharing_counts_rows_distinct_blobs_and_the_bytes_saved(tmp_path: Path) -> None:
    from blob_schema_support import add_attachment, add_item, add_outbound, make_db, seed_world
    from pyexchangeserver.store import blobstore, session_scope

    worker = module("rehearsal_worker")
    db = make_db(tmp_path)
    with session_scope(db.factory) as session:
        world = seed_world(session)
        x = blobstore.put(session, b"x" * 100)  # a body, shared by two items and a queued send
        y = blobstore.put(session, b"y" * 50)  # a body, alone
        z = blobstore.put(session, b"z" * 10)  # a file attached three times
        w = blobstore.put(session, b"w" * 5)  # a blob that is a body once and a file once
        blobstore.put(session, b"u" * 7)  # garbage: nothing refers to it
        item = add_item(session, world, mime_head=b"", mime_body_id=x, mime_len=100)
        add_item(session, world, mime_head=b"", mime_body_id=x, mime_len=100)
        add_item(session, world, mime_head=b"", mime_body_id=y, mime_len=50)
        add_item(session, world, mime_head=b"", mime_body_id=w, mime_len=5)
        add_outbound(session, mime_head=b"", body_id=x, mime_len=100)
        for _ in range(3):
            add_attachment(session, item, blob_id=z)
        add_attachment(session, item, blob_id=w)
    db.engine.dispose()
    document = worker.sharing(db.path)
    assert document["present"] == 1
    assert document["body"] == {
        "rows": 5,
        "distinct_blobs": 3,
        "bytes_referenced": 3 * 100 + 50 + 5,
        "bytes_stored": 155,
        "bytes_saved": 200,
    }
    assert document["file"] == {
        "rows": 4,
        "distinct_blobs": 2,
        "bytes_referenced": 3 * 10 + 5,
        "bytes_stored": 15,
        "bytes_saved": 20,
    }
    assert document["all"] == {
        "rows": 9,
        "distinct_blobs": 4,
        "bytes_referenced": 390,
        "bytes_stored": 165,
        "bytes_saved": 225,
    }
    assert document["blobs"] == {"rows": 5, "bytes": 172, "unreferenced": 1}


def test_the_sharing_of_a_copy_that_has_no_blob_store_yet_is_none(old_fixture_world: Path) -> None:
    assert module("rehearsal_worker").sharing(old_fixture_world) == {"present": 0}


def test_the_header_shapes_probe_of_item_2_28b_says_counts_the_filter_accepts(
    tmp_path: Path,
) -> None:
    """The probe is a module of the application with its own output; the filter takes it as it is,
    with the name of every shape the parser knows."""
    from blob_schema_support import add_item, make_db, seed_world
    from pyexchangeserver.admin import header_shapes
    from pyexchangeserver.store import session_scope

    flt = module("rehearsal_filter")
    shaped = [
        b"Bcc : x\r\nSubject: s\r\n\r\nbody",  # white space before the colon
        b"Subject: s\r\nthis is no header line\r\n\r\nbody",  # a stray line
        b"Subject: s\r\n: no name\r\nTo: a@b.example\r\n\r\nbody",  # no name
        b"From a@b.example Mon Jan  1 00:00:00 2024\r\nSubject: s\r\n\r\nbody",  # an mbox line
        b"Subject: s\r\n  \r\nTo: a@b.example\r\n\r\nbody",  # a line of white space
        b"Subject: s\rTo: a@b.example\r\n\r\nbody",  # a lone CR
        b" orphan\r\nSubject: s\r\n\r\nbody",  # a first line that continues nothing
        b"Subject: s\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\nBcc : y\r\n\r\n"
        b"z\r\n--b--\r\n",  # in a part
        b"Subject: fine\r\n\r\nbody",  # none
    ]
    db = make_db(tmp_path)
    with session_scope(db.factory) as session:
        world = seed_world(session)
        for raw in shaped:
            add_item(session, world, mime_blob_legacy=raw)
        add_item(session, world, subject="no message at all")
    report = header_shapes.probe(db.factory)
    db.engine.dispose()
    document = json.loads(json.dumps(report.as_dict()))
    assert flt.parse_counts(json.dumps(document)) == document
    assert document["items"] == 10 and document["messages"] == 9 and document["with_shape"] >= 6
    names = set(document["messages_by_shape"])
    assert {"top.obsolete_syntax", "top.stray_line", "top.empty_name", "top.lone_cr"} <= names
    assert any(name.startswith("nested.") for name in names)
    assert {n.split(".")[0] for n in names} == {"top", "nested"}


# =============================================================================================
# the whole rehearsal, on synthetic databases, as the orchestrator runs it
# =============================================================================================

ALL_STEPS = ["0", "1", "2", "3", "4", "5", "6", "7", "P1", "8", "9", "10", "11", "P2", "P3", "P4"]


@pytest.fixture(scope="module")
def fixture_run(
    old_fixture_world: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Rig, Result]:
    """One whole rehearsal of the fixture world (the tests that read what it printed share it)."""
    rig = make_rig(tmp_path_factory.mktemp("fixture-run"), old_fixture_world)
    return rig, rig.run()


def block_of(out: str, label: str) -> str:
    """The lines a step printed, from its ``[label]`` line to the next one."""
    found = re.search(rf"^\[{label}\] .*?(?=^\[|^figures)", out, re.MULTILINE | re.DOTALL)
    assert found is not None, label
    return found.group(0)


def test_every_step_runs_and_the_dumps_are_equal(fixture_run: tuple[Rig, Result]) -> None:
    rig, result = fixture_run
    assert result.code == 0, result.text
    assert result.err == ""
    assert step_lines(result.out) == dict.fromkeys(ALL_STEPS, "ok")
    assert [
        m.strip() for m in re.findall(r"^\[([ P0-9]+)\] ", result.out, re.MULTILINE)
    ] == ALL_STEPS
    # the dump before and the dump after steps 8, 9, 10 and 11 (by the code, and by the old columns)
    # are one digest; no row differs; nothing the commands printed was left unshown
    digests = digests_of(result.out)
    assert len(digests) == 6 and len(set(digests)) == 1
    assert result.out.count("all equal") == 5 and "DIFFER" not in result.out
    assert "other lines were printed and are not shown" not in result.out
    assert "rehearsal: every step and probe passed" in result.out
    # every row in the legacy form when it ends; each way of reading says what it is
    assert "rows in the new form: items 0, attachments 0, outbound 0" in result.out
    assert "as the previous release reads them (the old columns)" in block_of(result.out, " 2")
    assert "as the code reads" in block_of(result.out, " 8")
    assert "the old columns: 49 rows against 49 before" in block_of(result.out, " 9")


def test_each_step_is_timed_with_the_log_it_wrote_and_the_size_of_the_file_after(
    fixture_run: tuple[Rig, Result],
) -> None:
    _, result = fixture_run
    timed = re.findall(
        r"time ([0-9.]+) s \(cpu ([0-9.]+) s\), WAL written ([0-9.]+ (?:B|KiB|MiB)), "
        r"file after ([0-9.]+ (?:B|KiB|MiB)), scratch directory",
        result.out,
    )
    assert len(timed) == len(ALL_STEPS) - 1  # (every step and probe; the copy has no log to count)
    assert re.search(
        r"time [0-9.]+ s \(cpu [0-9.]+ s\), file [0-9.]+ MiB", block_of(result.out, " 0")
    )

    def written(label: str) -> str:
        found = re.search(r"WAL written ([0-9.]+ \w+)", block_of(result.out, label))
        assert found is not None, label
        return found.group(1)

    wal = {label: written(label) for label in (" 1", " 3", " 5", " 6", " 7", " 8", "10", "11")}
    assert wal[" 1"] == wal[" 5"] == wal[" 7"] == wal[" 8"] == "0 B"  # (they only read)
    for step in (
        " 3",
        " 6",
        "10",
        "11",
    ):  # (the migration, the backfill, the release, the way back)
        assert wal[step] != "0 B", step
    # the figures at the end are the same ones, in a table
    table = result.out.split("figures (step")[1]
    assert re.search(
        r"^\s+6\s+store-blobs\s+ok\s+[0-9.]+\s+[0-9.]+\s+[0-9.]+ (KiB|MiB)", table, re.M
    )


def test_the_probes_put_their_counts(fixture_run: tuple[Rig, Result]) -> None:
    _, result = fixture_run
    sharing = block_of(result.out, "P1")
    assert (
        "all.rows = 47" in sharing and "file.rows = 30" in sharing and "body.rows = 17" in sharing
    )
    saved = re.search(r"all\.bytes_saved = (\d+)", sharing)
    assert saved is not None and int(saved.group(1)) > 0  # (files are attached to several messages)
    q4 = block_of(result.out, "P2")
    assert "item_body.rows = 17" in q4 and "over_256k.rows = 0" in q4
    assert "buckets.256k_512k.rows = 0" in q4
    q7 = block_of(result.out, "P3")
    assert "attachments_in_messages.rows = 30" in q7 and "saving_per_mille = " in q7
    shapes = block_of(result.out, "P4")
    assert "items = 17" in shapes and "messages = 16" in shapes and "with_shape = 0" in shapes


def test_the_start_says_where_the_copy_is_what_a_kill_leaves_and_the_command_that_removes_it(
    fixture_run: tuple[Rig, Result],
) -> None:
    rig, result = fixture_run
    found = re.search(r"^scratch:  (\S+) \(mode 0700\)", result.out, re.MULTILINE)
    assert found is not None
    scratch = Path(found.group(1))
    assert scratch.parent == rig.scratch and scratch.name.startswith("pyx-rehearsal-")
    head = result.out.split("[ 0]")[0]  # (before anything is restored)
    said = " ".join(head.split())
    assert (
        "Killed with SIGKILL nothing can remove them: the directory stays, with the whole copy"
        in said
    )
    assert "the step that was running dies with this process" in said
    assert f"rm -rf -- {scratch}" in head
    assert "SIGINT, SIGTERM, SIGHUP" in said and "capped scope: " in head
    assert "scratch directory removed: the copy, its -wal and -shm, its backup" in result.out
    assert not scratch.exists() and rig.scratch_entries() == []


def test_the_copy_is_restored_from_the_replica_into_a_0700_directory_and_nothing_live_is_touched(
    fixture_run: tuple[Rig, Result],
) -> None:
    rig, result = fixture_run
    assert rig.modes.read_text(encoding="utf-8").split() == [
        "700"
    ]  # (the directory, when the restore wrote to it)
    (restore,) = rig.restore_log.read_text(encoding="utf-8").splitlines()
    words = restore.split()
    assert words[0] == "restore" and "-integrity-check" in words and words[-1] == str(rig.live)
    target = Path(words[words.index("-o") + 1])
    assert target.name == "copy.db" and target.parent.parent == rig.scratch
    assert "-timestamp" not in words  # (the latest)
    assert (
        not rig.live.exists() and list(rig.checkout.iterdir()) == []
    )  # (never made, never opened)
    assert list(rig.live.parent.iterdir()) == []


def test_every_command_ran_under_the_capped_scope(fixture_run: tuple[Rig, Result]) -> None:
    rig, _ = fixture_run
    lines = rig.scope_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 23  # (the scope check, the restore, 11 steps with their dumps, 4 probes)
    for line in lines:
        assert line.startswith("--user --scope --quiet -p MemoryMax=2G -p MemorySwapMax=1G -- "), (
            line
        )
    commands = "\n".join(lines)
    for expected in (
        "alembic upgrade head",
        "rehearsal_worker integrity",
        "rehearsal_worker dump",
        "pyexchange-admin check-folders",
        "pyexchange-admin store-blobs --dry-run",
        "pyexchange-admin store-blobs\n",
        "pyexchange-admin check-blobs --deep --compare-legacy",
        "pyxops.dbbackup",
        "pyexchange-admin store-blobs --release-legacy --i-have-a-fresh-backup",
        "pyexchange-admin unshare-blobs",
        "rehearsal_worker sharing",
        "rehearsal_worker q4",
        "rehearsal_worker q7",
        "pyexchangeserver.admin.header_shapes",
        "litestream restore",
    ):
        assert expected in commands + "\n", expected


def test_the_previous_release_read_the_copy_in_the_scratch_directory_and_nothing_else(
    fixture_run: tuple[Rig, Result],
) -> None:
    rig, _ = fixture_run
    runs = rig.previous_log.read_text(encoding="utf-8").splitlines()
    assert len(runs) == 2  # (steps 4 and 9)
    for run in runs:
        url, cwd, command = run.split(" ", 2)
        assert command == "check-folders"
        assert url.startswith(f"sqlite:///{rig.scratch}/pyx-rehearsal-") and url.endswith(
            "/copy.db"
        )
        assert cwd.startswith(f"{rig.scratch}/pyx-rehearsal-")  # (run from the scratch directory)


def test_the_run_leaves_nothing_behind(fixture_run: tuple[Rig, Result]) -> None:
    rig, result = fixture_run
    assert result.code == 0 and "[ 6] store-blobs: ok" in result.out  # (it did run, to the end)
    assert rig.left_behind() == []  # (the scratch root, the home, the temporary directory, ...)
    assert rig.scratch_entries() == [] and "could NOT be removed" not in result.out


def test_nothing_of_the_mail_is_shown_or_left_when_every_step_passes(
    tmp_path: Path, old_canary_world: Path
) -> None:
    chatty = (
        'echo "every mailbox has its default folders"\n'
        f'echo "{C_ADDRESS}: {C_SUBJECT} is not where {C_BODY} left it"\n'
    )
    rig = make_rig(tmp_path, old_canary_world, previous=chatty)
    # (this one copies a backup, and puts a probe of its own: a module of the release, run last)
    result = rig.run(
        "--backup", str(old_canary_world), "--probe", "again=pyexchangeserver.admin.header_shapes"
    )
    assert result.code == 0, result.text
    assert step_lines(result.out) == {**dict.fromkeys(ALL_STEPS, "ok"), "P5": "ok"}
    assert "items = 4" in block_of(result.out, "P5")
    assert not rig.restore_log.exists() and "copied the backup" in result.out
    assert_nothing_of_the_mail_was_shown(rig, result)
    # the previous release's extra line was counted at steps 4 and 9, and shown at neither
    assert result.out.count("(1 other lines were printed and are not shown)") == 2
    assert len(set(digests_of(result.out))) == 1 and "DIFFER" not in result.out
    # the canary world has what the probes look for: a body over 256 KiB and a file kept once
    assert "over_256k.rows = 1" in block_of(result.out, "P2")
    shared = re.search(r"file\.bytes_saved = (\d+)", block_of(result.out, "P1"))
    assert shared is not None and int(shared.group(1)) > 0


def test_a_step_that_fails_with_an_exception_whose_statement_had_a_canary_as_a_parameter(
    tmp_path: Path, old_canary_world: Path
) -> None:
    rig = make_rig(tmp_path, old_canary_world)
    rig.mode("fail")
    # the premise: that exception does carry the canary, as a bound parameter, to its traceback
    copy = tmp_path / "premise.db"
    shutil.copyfile(old_canary_world, copy)
    premise = subprocess.run(
        [str(REPO / ".venv" / "bin" / "python"), str(rig.release / "fail.py")],
        env={"PYEXCHANGE_DATABASE_URL": f"sqlite:///{copy}", "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (
        premise.returncode != 0 and "[parameters:" in premise.stderr and C_SUBJECT in premise.stderr
    )
    result = rig.run()
    assert result.code == 16, result.text  # step 6, the backfill
    steps = step_lines(result.out)
    assert steps["5"] == "ok" and steps["6"] == "FAILED" and "7" not in steps  # (it stopped there)
    assert "(exit status 1)" in block_of(result.out, " 6")
    assert re.search(r"\(\d+ other lines were printed and are not shown\)", result.out)
    assert (
        rig.modes.read_text(encoding="utf-8").split() == ["700"]
        and "scratch directory removed" in result.out
    )
    assert_nothing_of_the_mail_was_shown(rig, result)


def test_a_subprocess_that_prints_a_canary_and_fails_is_the_step_that_failed(
    tmp_path: Path, old_canary_world: Path
) -> None:
    failing = f'echo "{C_ADDRESS}: Inbox is missing; {C_SUBJECT}"\nexit 1\n'
    rig = make_rig(tmp_path, old_canary_world, previous=failing)
    result = rig.run()
    assert result.code == 14, result.text  # step 4
    steps = step_lines(result.out)
    assert steps["3"] == "ok" and steps["4"] == "FAILED" and "5" not in steps
    assert "previous release: exit status 1" in result.out
    assert_nothing_of_the_mail_was_shown(rig, result)


def test_a_restore_that_fails_ends_the_run_at_the_copy_and_shows_nothing_of_what_it_printed(
    tmp_path: Path, old_canary_world: Path
) -> None:
    rig = make_rig(tmp_path, old_canary_world)
    (rig.root / "restore-fails").write_text("", encoding="utf-8")
    result = rig.run()
    assert result.code == 10, result.text
    assert "the copy: FAILED: the restore exited 1" in result.out
    assert "run the same restore by hand" in result.out
    assert "[ 1]" not in result.out
    assert_nothing_of_the_mail_was_shown(rig, result)


def test_a_wrong_conversion_is_found_by_the_dump_compare_and_the_run_fails(
    tmp_path: Path, old_fixture_world: Path
) -> None:
    """A backfill that changes one byte of one message, in the new form and the old column alike, so
    that the commands' own checks (the join against the legacy bytes, the audit) are satisfied. The
    dump taken before anything ran is what finds it."""
    rig = make_rig(tmp_path, old_fixture_world)
    rig.mode("mutate")
    with contextlib.closing(sqlite3.connect(old_fixture_world)) as con:
        (mutated,) = con.execute(
            "SELECT id FROM item WHERE mime_blob IS NOT NULL AND length(mime_blob) > 100 "
            "ORDER BY id LIMIT 1"
        ).fetchone()
    result = rig.run()
    assert result.code == 18, result.text  # step 8, the dump after
    steps = step_lines(result.out)
    assert (
        steps["6"] == "ok" and steps["7"] == "ok" and steps["8"] == "FAILED"
    )  # (their checks pass)
    assert "9" not in steps and "[ 9]" not in result.out
    assert "1 DIFFER" in result.out
    assert re.search(
        rf"item {mutated}: \d+ bytes, sha256 [0-9a-f]{{12}}\.\.\. before; ", result.out
    )
    assert len(set(digests_of(result.out))) == 2  # (the dump before and the dump after differ)
    assert rig.modes.read_text(encoding="utf-8").split() == [
        "700"
    ]  # (the directory, private while it held the copy)
    assert rig.scratch_entries() == [] and "scratch directory removed" in result.out


def test_a_backfill_that_destroys_the_legacy_bytes_is_found_by_the_previous_release_s_reading(
    tmp_path: Path, old_fixture_world: Path
) -> None:
    """The soak keeps the old bytes so that the previous release still reads the copy (step 9)."""
    rig = make_rig(tmp_path, old_fixture_world)
    rig.mode("destroy")
    result = rig.run()
    assert result.code == 19, result.text
    steps = step_lines(result.out)
    assert steps["8"] == "ok" and steps["9"] == "FAILED" and "10" not in steps
    assert "the old columns: 49 rows against 49 before, 1 DIFFER" in result.out
    assert rig.scratch_entries() == []


def read_until(proc: subprocess.Popen[str], needle: str, seconds: float = 120.0) -> str:
    """What the run has printed, read as it comes, until it has printed ``needle``."""
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    seen = ""
    deadline = time.monotonic() + seconds
    while needle not in seen:
        left = deadline - time.monotonic()
        assert left > 0, f"{needle!r} never came: {seen!r}"
        ready, _, _ = select.select([fd], [], [], min(left, 1.0))
        if ready:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            seen += chunk.decode()
    return seen


def wait_for(condition: Any, seconds: float = 180.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it never happened"
        time.sleep(0.1)


def blocked_run(rig: Rig) -> tuple[subprocess.Popen[str], str, Path, int]:
    """Start a run whose backfill waits; return it, what it printed, its scratch directory and the
    pid of the step that is waiting."""
    rig.mode("block")
    proc = rig.start()
    seen = read_until(proc, "capped scope:")
    found = re.search(r"^scratch:  (\S+) \(mode 0700\)", seen, re.MULTILINE)
    assert found is not None, seen
    scratch = Path(found.group(1))
    wait_for(rig.blocker.exists)
    wait_for(lambda: rig.blocker.read_text(encoding="utf-8").strip() != "")
    return proc, seen, scratch, int(rig.blocker.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("signum", "status"),
    [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)],
)
def test_a_signal_ends_the_step_that_is_running_and_removes_the_copy(
    tmp_path: Path, old_fixture_world: Path, signum: signal.Signals, status: int
) -> None:
    rig = make_rig(tmp_path, old_fixture_world)
    proc, seen, scratch, waiting = blocked_run(rig)
    try:
        assert stat.S_IMODE(scratch.stat().st_mode) == 0o700 and scratch.parent == rig.scratch
        assert (scratch / "copy.db").is_file()  # (the copy is there, and the backfill is waiting)
        proc.send_signal(signum)
        rest, err = proc.communicate(timeout=90)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    out = seen + rest
    assert proc.returncode == status, out + err
    assert not scratch.exists() and rig.scratch_entries() == []
    assert gone_soon(waiting), "the step that was running is still running"
    assert f"rehearsal: interrupted by signal {int(signum)}" in out
    assert "scratch directory removed" in out
    assert "[ 6]" not in out  # (the step never finished)


def test_after_a_kill_the_copy_stays_the_step_dies_with_the_run_and_the_printed_command_removes_it(
    tmp_path: Path, old_fixture_world: Path
) -> None:
    rig = make_rig(tmp_path, old_fixture_world)
    proc, seen, scratch, waiting = blocked_run(rig)
    try:
        proc.send_signal(signal.SIGKILL)
        proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == -signal.SIGKILL
    # what is left: the directory, private, with the copy in it
    assert scratch.is_dir() and stat.S_IMODE(scratch.stat().st_mode) == 0o700
    assert (scratch / "copy.db").is_file() and (scratch / "digests" / "1-before.tsv").is_file()
    assert gone_soon(waiting), "the step went on running after the run was killed"
    # the command printed at the start removes it
    line = next(ln for ln in seen.splitlines() if ln.strip().startswith("rm -rf -- "))
    subprocess.run(shlex.split(line.strip()), check=True)
    assert not scratch.exists()


def test_an_unexpected_failure_says_its_class_and_nothing_else_and_the_copy_is_still_removed(
    tmp_path: Path, old_fixture_world: Path
) -> None:
    import io

    from pyxops.common import Settings

    rehearsal = module("rehearsal")
    rig = make_rig(tmp_path, old_fixture_world)

    class Exploding(rehearsal.StepRunner):
        def run(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError(f"{C_SUBJECT} {C_ADDRESS} {C_BODY}")

    def restore(cmd: list[str], **_kwargs: Any) -> Completed:
        shutil.copyfile(old_fixture_world, cmd[cmd.index("-o") + 1])
        return Completed(0, "", "")

    settings = Settings(
        app_env_file=rig.root / "etc" / "pyexchange.env",
        app_dir=rig.checkout,
        backup_dir=rig.root / "etc" / "backup",
        litestream_bin=rig.env["PYX_OPS_LITESTREAM_BIN"],
    )
    out = io.StringIO()
    status = rehearsal.main(
        [
            "--previous-dir",
            str(rig.previous),
            "--scratch-root",
            str(rig.scratch),
            "--release-dir",
            str(REPO),
            "--no-scope",
            "--disk-limit-percent",
            "99.9",
        ],
        settings=settings,
        restore=restore,
        runner=Exploding(()),
        out=out,
    )
    shown = out.getvalue()
    assert status == 70 and "internal error: RuntimeError" in shown
    assert no_canary(shown) and rig.scratch_entries() == []
    assert "scratch directory removed" in shown


def test_a_scratch_directory_that_cannot_be_removed_is_said_with_the_command_and_status_4(
    tmp_path: Path, old_fixture_world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from pyxops.common import Settings

    rehearsal = module("rehearsal")
    rig = make_rig(tmp_path, old_fixture_world)

    class Exploding(rehearsal.StepRunner):
        def run(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("stop here")

    def restore(cmd: list[str], **_kwargs: Any) -> Completed:
        shutil.copyfile(old_fixture_world, cmd[cmd.index("-o") + 1])
        return Completed(0, "", "")

    monkeypatch.setattr(rehearsal.shutil, "rmtree", lambda *a, **k: None)
    monkeypatch.setattr(rehearsal.time, "sleep", lambda _seconds: None)
    settings = Settings(
        app_env_file=rig.root / "etc" / "pyexchange.env",
        app_dir=rig.checkout,
        backup_dir=rig.root,
        litestream_bin=rig.env["PYX_OPS_LITESTREAM_BIN"],
    )
    out = io.StringIO()
    argv = ["--previous-dir", str(rig.previous), "--scratch-root", str(rig.scratch)]
    argv += ["--release-dir", str(REPO), "--no-scope", "--disk-limit-percent", "99.9"]
    status = rehearsal.main(argv, settings=settings, restore=restore, runner=Exploding(()), out=out)
    (left,) = rig.scratch_entries()
    try:
        assert status == 4
        assert "could NOT be removed" in out.getvalue()
        assert f"rm -rf -- {left}" in out.getvalue()
    finally:
        shutil.rmtree(left)


def test_help_names_the_exit_statuses_and_every_option() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "pyxops.rehearsal", "--help"],
        cwd=OPS,
        env={**os.environ, "PYTHONPATH": str(OPS)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0
    for word in (
        "--previous-dir",
        "--scratch-root",
        "--release-dir",
        "--backup",
        "--scope-command",
        "--no-scope",
        "--step-timeout",
        "--probe",
        "Exit status",
    ):
        assert word in done.stdout, word
