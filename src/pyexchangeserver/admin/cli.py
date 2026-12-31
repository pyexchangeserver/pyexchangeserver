"""``pyexchange-admin`` — manage users, mailboxes, devices, and folder ACLs.

pyexchange-admin init-db
pyexchange-admin add-user alice@example.com --display-name "Alice" [--password-stdin]
pyexchange-admin add-user room1@example.com --mailbox-type Room
pyexchange-admin add-user dmarc-reports@example.com --no-login
pyexchange-admin dmarc-report [--days 7] [--mailbox ADDRESS] [--json] [--no-dns]
pyexchange-admin dkim-keygen example.net [--selector default] [--dir /etc/pyexchangeserver/dkim]
pyexchange-admin add-alias alice@example.com a@other.example [--no-dns]
pyexchange-admin remove-alias a@other.example
pyexchange-admin list-aliases [alice@example.com]
pyexchange-admin set-password alice@example.com [--password-stdin]
pyexchange-admin list-users
pyexchange-admin disable-user alice@example.com
pyexchange-admin enable-user alice@example.com
pyexchange-admin delete-user alice@example.com --confirm alice@example.com  (disabled accounts only)
pyexchange-admin remove-device alice@example.com [--device-id ID]
pyexchange-admin get-folder-permission alice@example.com [--folder calendar]
pyexchange-admin set-folder-permission alice@example.com Reviewer [--folder calendar]
pyexchange-admin reset-sync alice@example.com | --all  (--all: every mailbox, after a restore)
pyexchange-admin check-folders
pyexchange-admin check-blobs [--deep] [--compare-legacy]
pyexchange-admin repair-blobs [--apply]
pyexchange-admin store-blobs [--dry-run | --verify] [--pause MS]
pyexchange-admin store-blobs --release-legacy --i-have-a-fresh-backup FILE [--dry-run] [--pause MS]
pyexchange-admin unshare-blobs [--dry-run] [--keep-blobs] [--pause MS]
pyexchange-admin reparse-mail alice@example.com [--apply] [--folder inbox] [--since 2026-07-01]
pyexchange-admin repair-all-day alice@example.com [--apply] [--folder calendar]
pyexchange-admin empty-mailbox alice@example.com --before 2026-10-16T12:00:00Z [--apply] [--json]
pyexchange-admin web-sessions-revoke alice@example.com | --all
pyexchange-admin web-totp-reset alice@example.com
pyexchange-admin admin-enrol-code alice@example.com

``add-user`` and ``set-password`` ask for the password twice, hidden, unless it is given. A script
gives it with ``--password-stdin``: one line of standard input, its line end removed (an empty one
is refused). ``--password VALUE`` still works but warns on stderr, because an argument is visible to
other local processes and in shell history; the two options cannot be combined.

A role, an account, an alias or a password changed here is told to the same people as one changed in
the admin panel: in their Inbox, and on the phone where alerts are set up (docs/operations.md,
Notices). For the phone a command may wait a few seconds after it has said what it did.

Safe to run against a database a live server has open: the store engine uses
WAL journal mode with a ``busy_timeout`` and BEGIN IMMEDIATE transactions
(see :mod:`pyexchangeserver.store.database`), so this process's short write
transactions serialize with the server's instead of erroring, and the server
re-reads device/ACL state from the database on every request. The
``remove-device`` / ``*-folder-permission`` commands exist for exactly that
live-server case — they are the SUT-control surface for the MS-ASCMD
Interop-TestSuites run (``interop/sut-scripts/``). ``reset-sync`` is the operator's
tool for clients that cached a bad state: it rolls ONE mailbox's sync epoch (the
backup-restore signal, :mod:`pyexchangeserver.store.epoch`) so that every EAS and
EWS client of that mailbox starts over, with the same short write
transaction. ``reparse-mail`` re-reads the stored MIME of mail delivered before the delivery parser
was fixed (:mod:`pyexchangeserver.admin.reparse`): a dry run unless ``--apply``, in short
transactions, each changed message getting a new change number so clients sync it.
``repair-all-day`` rewrites the all-day events a Mac made before the date model (stored as the
instants of its local midnight, with no zone) as the date range and zone they stand for
(:mod:`pyexchangeserver.admin.repair_all_day`): the same dry-run-by-default, short-transaction
discipline, each repaired event sent to the devices once.
``empty-mailbox`` deletes every item CREATED before ``--before`` (all folders, with attachments,
recipients and properties) and the user folders left empty, at the store level -- it sends nothing
-- in short transactions, then rolls the sync epoch like ``reset-sync``
(:mod:`pyexchangeserver.admin.empty_mailbox`); a dry run unless ``--apply``, counts only,
idempotent. ``check-blobs`` audits the blob store (:mod:`pyexchangeserver.store.blobstore`): every
count, reference, size and length, and with ``--deep`` the SHA-256 of every blob's bytes. It
only reads (the read-only engine: it never asks for the write lock and cannot write), prints counts
and ids and never a byte of a message, and exits 1 on a violation; with ``--compare-legacy`` it also
holds every row in both forms to its legacy bytes (I7). ``store-blobs``, ``unshare-blobs`` and
``repair-blobs`` move stored messages into the blob store and back and mend its counts
(:mod:`pyexchangeserver.admin.blobs`: the backfill that keeps the legacy bytes, the release that
empties them after a fresh backup, the inverse for a code rollback); all online, in short
transactions, none printing a subject, an address or a byte.
"""

from __future__ import annotations

import argparse
import getpass
import json
import secrets
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from .. import dmarc_reports
from ..adminops import access, accounts, aliases, audit, enrol, notices, pushhook, roles, sharing
from ..adminops import settings as admin_settings
from ..adminops.aliases import dns_lookup  # the name tests patch
from ..adminops.domains import address_domain, ensure_domain, has_domain
from ..config import Config
from ..security import hash_password
from ..store import (
    Folder,
    SpecialFolder,
    User,
    UserAddress,
    WebPending,
    WebSession,
    app_passwords,
    audit_folder_sets,
    blobstore,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    get_folder_permission,
    list_delegates,
    normalize_access_rights,
    normalize_grantee,
    session_scope,
    user_by_address,
)
from ..store.schema import ensure_schema_for
from ..store.service import folder_by_role
from . import blobs, repair_all_day
from .dkim_keygen import KeygenError, generate_key
from .empty_mailbox import DEFAULT_BATCH_SIZE as EMPTY_BATCH_SIZE
from .empty_mailbox import KINDS, empty_mailbox, plan_empty
from .empty_mailbox import summary_lines as empty_summary_lines
from .reparse import DEFAULT_BATCH_SIZE, DEFAULT_LIMIT, Options, reparse_mailbox, summary_lines


def _factory(config: Config):  # noqa: ANN202 - internal helper
    engine = create_db_engine(config.database_url)
    return create_session_factory(engine), engine


def cmd_init_db(config: Config, _args: argparse.Namespace) -> int:
    _factory_, engine = _factory(config)
    ensure_schema_for(engine, config.migrations_dir)
    print(f"schema initialised at {config.database_url}")
    return 0


def _read_password(supplied: str | None, *, from_stdin: bool = False) -> str:
    """The password ``add-user`` / ``set-password`` is to set.

    ``--password`` is used as given, with a warning on stderr: an argument is visible to other
    local processes and in shell history. ``--password-stdin`` reads one line of
    standard input, minus its line end (nothing else is trimmed), and refuses an empty one. With
    neither, the password is prompted for twice, hidden.
    """
    if supplied:
        print(
            "WARNING: a password given with --password is visible to other local processes and "
            "in shell history; use --password-stdin",
            file=sys.stderr,
        )
        return supplied
    if from_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
        if not password:
            raise SystemExit("the password on standard input is empty")
        return password
    password = getpass.getpass("Password: ")
    if password != getpass.getpass("Confirm password: "):
        raise SystemExit("passwords do not match")
    return password


def _print_enrol_code(session: Session, user: User) -> None:
    """For an admin with no two-step: make and print the one-time code its enrolment needs. It is
    shown here and nowhere else; an admin with two-step needs nothing."""
    if not enrol.required(session, user):
        return
    code = enrol.issue(session, user)
    print(f"  {user.primary_address} has no two-step sign-in. To set it up (Settings, Two-step),")
    print(f"  the one-time code is {code}  (valid one hour, works once).")


def _is_being_set_up(session: Session) -> bool:
    """Whether the server is still being set up from here: no admin has used the code this command
    line gave them to set up two-step sign-in, so nobody can open the admin yet. The accounts and
    aliases made until then are no news to anybody, and a new Inbox should not begin with a list of
    them."""
    return all(enrol.waiting(session, admin) for admin in notices.active_admins(session))


def cmd_add_user(config: Config, args: argparse.Namespace) -> int:
    factory, engine = _factory(config)
    ensure_schema_for(engine, config.migrations_dir)
    if args.no_login:
        if args.password:
            print("--no-login and --password cannot be combined", file=sys.stderr)
            return 1
        if args.password_stdin:
            print("--no-login and --password-stdin cannot be combined", file=sys.stderr)
            return 1
        # A mailbox mail is delivered to and nobody signs in to (a system address such as the
        # DMARC report collector): the password is random, used once to make the hash, and
        # never shown or kept, so no EAS / EWS / SMTP login can ever succeed for it.
        password = secrets.token_urlsafe(48)
    else:
        password = _read_password(args.password, from_stdin=args.password_stdin)
    with session_scope(factory) as session:
        user = create_user(
            session,
            args.address,
            password,
            display_name=args.display_name or "",
            given_name=args.given_name or "",
            surname=args.surname or "",
            mailbox_type=args.mailbox_type,
        )
        session.flush()
        kind = "room" if args.mailbox_type == "Room" else "user"
        print(f"created {kind} {user.primary_address} (id={user.id}) with default folders")
        first = session.scalar(select(func.count()).select_from(User)) == 1
        # The domain's row is made silently (stdout is pinned); the audit row and the notice say so.
        domain = address_domain(user.primary_address)
        new_domain = domain if ensure_domain(session, domain) else ""
        audit.record(
            session,
            action="user-create",
            target=user.primary_address,
            detail={
                "kind": "NoLogin" if args.no_login else kind.capitalize(),
                "first_account": first,
            },
        )
        if roles.promote_first_user(session, user, no_login=args.no_login):
            print("  the first account of this server: it is the admin (grant-admin adds others)")
            _print_enrol_code(session, user)
        if args.no_login:
            print("  no-login mailbox: it receives mail, but nobody can sign in to it")
        if not _is_being_set_up(session):
            notices.account_created(
                session, user, actor_address=audit.CLI_ACTOR, new_domain=new_domain
            )
    return 0


def cmd_set_password(config: Config, args: argparse.Namespace) -> int:
    factory, engine = _factory(config)
    ensure_schema_for(engine, config.migrations_dir)
    password = _read_password(args.password, from_stdin=args.password_stdin)
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == args.address))
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        app_passwords.replace_password(session, user, hash_password(password))
        audit.record(session, action="user-password-reset", target=user.primary_address)
        notices.password_reset(session, user, actor_address=audit.CLI_ACTOR)
        print(f"password updated for {user.primary_address}")
    return 0


def _lookup_user(session, address: str) -> User | None:  # noqa: ANN001 - Session
    user = session.scalar(select(User).where(User.primary_address == address))
    if user is None:
        print(f"no such user: {address}", file=sys.stderr)
    return user


def _lookup_folder(session, user: User, role: str) -> Folder | None:  # noqa: ANN001 - Session
    """The user's special folder for ``role`` (a :class:`SpecialFolder` value)."""
    mailbox = user.mailbox
    if mailbox is None:
        print(f"user has no mailbox: {user.primary_address}", file=sys.stderr)
        return None
    folder = folder_by_role(session, mailbox.id, SpecialFolder(role))
    if folder is None:
        print(f"no {role!r} folder in mailbox of {user.primary_address}", file=sys.stderr)
    return folder


def cmd_remove_device(config: Config, args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        user = _lookup_user(session, args.address)
        if user is None:
            return 1
        count = access.remove_device_rows(session, user, device_id=args.device_id)
        scope = f"device {args.device_id!r}" if args.device_id else "all devices"
        print(f"removed {count} device partnership(s) ({scope}) for {user.primary_address}")
    return 0


def cmd_reset_sync(config: Config, args: argparse.Namespace) -> int:
    """Roll one mailbox's sync epoch: all its clients resync from scratch.

    The address is the user's primary SMTP address or an alias (case-insensitive); an address
    that is no local user is refused (exit 1) and nothing is written. Prints the user, the old
    and new epoch (first eight characters) and what each protocol will do about it.
    """
    if args.all == (args.address is not None):
        args.reset_parser.error("give one address, or --all")
    factory, _engine = _factory(config)
    if args.all:
        return _reset_sync_all(factory)
    with session_scope(factory) as session:
        user = user_by_address(session, args.address.strip())
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        mailbox = user.mailbox
        if mailbox is None:
            print(f"user has no mailbox: {user.primary_address}", file=sys.stderr)
            return 1
        reset = access.reset_sync(session, user)
        old, new, devices = reset.old_epoch, reset.new_epoch, reset.devices
        print(
            f"reset sync for {user.primary_address}: sync epoch {old[:8]} -> {new[:8]}\n"
            f"  EAS: {devices} device partnership(s) answer their next sync with Status 3/9 "
            f"and start again from SyncKey 0\n"
            f"  EWS: the next SyncFolderItems / SyncFolderHierarchy is a full sync"
        )
    return 0


def _reset_sync_all(factory: sessionmaker[Session]) -> int:
    """``reset-sync --all``: the step after a database restore, which brings back every old epoch
    (a restore is not detected by the server). One transaction: all mailboxes or none."""
    with session_scope(factory) as session:
        users = session.scalars(select(User).order_by(User.primary_address)).all()
        rolled = 0
        for user in users:
            if user.mailbox is None:
                continue
            reset = access.reset_sync(session, user)
            rolled += 1
            print(
                f"reset sync for {user.primary_address}: "
                f"sync epoch {reset.old_epoch[:8]} -> {reset.new_epoch[:8]}"
            )
        print(f"{rolled} mailbox(es): every client starts over on its next sync")
    return 0


def cmd_check_folders(config: Config, args: argparse.Namespace) -> int:
    """Report every mailbox whose default folder set is damaged (a lost, duplicated or displaced
    Inbox, Calendar, ...); read-only. Exit 1 if any, 0 when every mailbox is intact.

    (A database made by an older build lacks the non-IPM mailbox root until the server first
    starts on this one and upgrades it -- it shows up here as missing until then.)"""
    factory, _engine = _factory(config)
    report = audit_folder_sets(factory, log_errors=False)
    for address, problems in report.items():
        print(f"{address}: " + "; ".join(problems))
    if not report:
        print("every mailbox has its default folders")
    return 1 if report else 0


def _no_database(config: Config) -> bool:
    """Say so (on stderr) and return True if the database is a file that is not there: no command
    of the blob store makes one."""
    url = make_url(config.database_url)
    if (
        url.get_backend_name() == "sqlite"
        and url.database not in (None, "", ":memory:")
        and not Path(str(url.database)).is_file()
    ):
        print(f"no database at {url.database}", file=sys.stderr)
        return True
    return False


def cmd_check_blobs(config: Config, args: argparse.Namespace) -> int:
    """Audit the blob store (:func:`pyexchangeserver.store.blobstore.audit`); read-only.

    Exit 0 when every count, reference, size and length agrees (and, with ``--deep``, every blob's
    bytes are the ones its SHA-256 is of; with ``--compare-legacy``, every row in both forms joins
    to exactly its legacy bytes), 1 on a violation, 2 when there is no database at the path
    (nothing is made). It uses the read-only engine, so it never asks for the write lock -- a live
    server is not held up by it, deep or not -- and the database refuses it a write. Its report is
    counts and ids; it prints no byte of a message, no subject and no address.
    """
    if _no_database(config):
        return 2
    engine = create_read_only_engine(config.database_url)
    try:
        read = create_read_session_factory(engine)
        with read() as session:
            report = blobstore.audit(session, deep=args.deep)
        for line in report.lines():
            print(line)
        ok = report.ok
        if args.compare_legacy and blobstore.SCHEMA_MISSING not in report.codes():
            print("compare with the legacy bytes (I7):")
            compared = blobs.compare_legacy(read)
            for line in compared.lines():
                print(line)
            ok = ok and compared.ok
    finally:
        engine.dispose()
    return 0 if ok else 1


def _blob_store_ready(config: Config) -> int | None:
    """``None`` if the blob commands can work on the database; else the exit code to stop with,
    after saying why: no database (2), or no blob store in it yet (1: a migration has not run)."""
    if _no_database(config):
        return 2
    engine = create_read_only_engine(config.database_url)
    try:
        with create_read_session_factory(engine)() as session:
            missing = blobstore.missing_schema(session)
    finally:
        engine.dispose()
    if missing:
        print(
            "the blob store is not in this database (a migration has not run: pyx-deploy runs "
            f"them, or alembic upgrade head): missing {', '.join(missing[:6])}",
            file=sys.stderr,
        )
        return 1
    return None


def _blob_run(args: argparse.Namespace) -> tuple[blobs.Limits, blobs.Hooks]:
    """The slices and the manners of a blob command: ``--pause`` is in milliseconds; what it has to
    say while it waits goes to stderr."""
    limits = blobs.Limits(pause=args.pause / 1000.0)
    hooks = blobs.Hooks(say=lambda text: print(text, file=sys.stderr))
    return limits, hooks


def cmd_store_blobs(config: Config, args: argparse.Namespace) -> int:
    """The backfill (:func:`pyexchangeserver.admin.blobs.backfill`), its dry run and its comparison
    (``--verify``), and, with ``--release-legacy``, the release of the legacy bytes after a backup.

    Exit 0 when it did what it was asked and every row it dealt with joined to its legacy bytes, 1
    when a row did not (named by table and id), the database has no blob store yet, or the backup
    will not do, 2 for flags that contradict each other or no database. See the module of the
    commands for the slices and the manners.
    """
    if args.pause < 0:
        print("--pause must be 0 or more (milliseconds)", file=sys.stderr)
        return 2
    if args.dry_run and args.verify:
        print("--dry-run and --verify do different things: use one", file=sys.stderr)
        return 2
    if args.verify and args.release_legacy:
        print(
            "--verify only compares: it cannot be combined with --release-legacy", file=sys.stderr
        )
        return 2
    if args.backup and not args.release_legacy:
        print("--i-have-a-fresh-backup belongs to --release-legacy", file=sys.stderr)
        return 2
    if args.release_legacy and not args.backup and not args.dry_run:
        print(
            "--release-legacy destroys the legacy bytes: it needs --i-have-a-fresh-backup FILE, a "
            "backup taken after the last conversion (docs/operations.md, The blob store)",
            file=sys.stderr,
        )
        return 2
    stop = _blob_store_ready(config)
    if stop is not None:
        return stop
    limits, hooks = _blob_run(args)
    with blobs.open_engines(config.database_url) as engines:
        if args.verify:
            print("store-blobs --verify: every row in both forms against its legacy bytes")
            compared = blobs.compare_legacy(engines.read, limits=limits, hooks=hooks)
            for line in compared.lines():
                print(line)
            return 0 if compared.ok else 1
        if args.release_legacy:
            try:
                released = blobs.release_legacy(
                    engines,
                    backup=Path(args.backup) if args.backup else None,
                    limits=limits,
                    hooks=hooks,
                    dry_run=args.dry_run,
                )
            except blobs.BackupRefusedError as refused:
                for reason in refused.reasons:
                    print(f"refused: {reason}", file=sys.stderr)
                return 1
            for line in released.lines():
                print(line)
            return 0 if released.ok else 1
        report = blobs.backfill(engines, limits=limits, hooks=hooks, dry_run=args.dry_run)
    for line in report.lines():
        print(line)
    return 0 if report.ok else 1


def cmd_unshare_blobs(config: Config, args: argparse.Namespace) -> int:
    """The inverse of the backfill, for a code rollback
    (:func:`pyexchangeserver.admin.blobs.unshare`): every row in the new form gets its legacy form
    back and loses the new one, and the blobs nothing refers to are deleted (``--keep-blobs`` leaves
    them as garbage). Run with the release that wrote the new form still installed and the service
    stopped (docs/operations.md, Upgrading and rolling back)."""
    if args.pause < 0:
        print("--pause must be 0 or more (milliseconds)", file=sys.stderr)
        return 2
    stop = _blob_store_ready(config)
    if stop is not None:
        return stop
    limits, hooks = _blob_run(args)
    with blobs.open_engines(config.database_url) as engines:
        report = blobs.unshare(
            engines, limits=limits, hooks=hooks, dry_run=args.dry_run, reclaim=not args.keep_blobs
        )
    for line in report.lines():
        print(line)
    return 0 if report.ok else 1


def cmd_repair_blobs(config: Config, args: argparse.Namespace) -> int:
    """Recount ``blob.refs`` from the references (:func:`pyexchangeserver.admin.blobs.repair`); a
    dry run unless ``--apply``. Exit 1 when a recount is pending (dry run) or the audit finds what
    a recount does not mend; it deletes nothing and writes no message byte."""
    stop = _blob_store_ready(config)
    if stop is not None:
        return stop
    with blobs.open_engines(config.database_url) as engines:
        report = blobs.repair(engines, apply=args.apply)
    for line in report.lines():
        print(line)
    return 0 if report.ok else 1


def _parse_when(text: str) -> datetime:
    """An ISO date or date-time (``2026-07-01``, ``2026-10-14T06:00``); no zone means UTC."""
    when = datetime.fromisoformat(text)
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def cmd_reparse_mail(config: Config, args: argparse.Namespace) -> int:
    """Re-read the stored MIME of a mailbox's received mail and bring its attachment rows, body and
    preview to what delivery makes of it today. A dry run unless ``--apply``."""
    try:
        since = _parse_when(args.since) if args.since else None
        before = _parse_when(args.before) if args.before else None
    except ValueError as exc:
        print(f"bad date: {exc}", file=sys.stderr)
        return 1
    if args.limit < 0 or args.batch_size < 1:
        print("--limit must be 0 or more and --batch-size 1 or more", file=sys.stderr)
        return 1
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        user = user_by_address(session, args.address.strip())
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        mailbox = user.mailbox
        if mailbox is None:
            print(f"user has no mailbox: {user.primary_address}", file=sys.stderr)
            return 1
        mailbox_id, address = mailbox.id, user.primary_address
        folder_ids: list[int] | None = None
        if args.folder:
            folder_ids = []
            folders = session.scalars(select(Folder).where(Folder.mailbox_id == mailbox_id)).all()
            for wanted in args.folder:
                key = wanted.strip().casefold()
                found = [
                    f.id
                    for f in folders
                    if (f.special_role or "").casefold() == key
                    or (f.display_name or "").casefold() == key
                ]
                if not found:
                    names = sorted({f.special_role or f.display_name for f in folders})
                    print(
                        f"no folder {wanted!r} in the mailbox of {address} (have: "
                        f"{', '.join(n for n in names if n)})",
                        file=sys.stderr,
                    )
                    return 1
                folder_ids.extend(found)
    options = Options(
        apply=args.apply,
        prune_stale=args.prune_stale,
        folders=folder_ids,
        since=since,
        before=before,
        limit=args.limit,
        batch_size=args.batch_size,
    )
    print(
        f"{'APPLYING to' if options.apply else 'DRY RUN on'} {address}"
        + ("" if options.apply else " -- nothing is written; add --apply to write")
    )
    totals = reparse_mailbox(factory, mailbox_id, options)
    print("\n".join(summary_lines(totals, options)))
    if options.apply and totals.changed:
        print(
            "clients see each changed message at their next sync (EAS Change, EWS SyncFolderItems "
            "Update); a held Ping/IDLE notices within its poll interval"
        )
    return 1 if totals.errors else 0


def cmd_empty_mailbox(config: Config, args: argparse.Namespace) -> int:
    """Delete everything in a mailbox created before ``--before`` (a dry run unless ``--apply``)."""
    try:
        before = _parse_when(args.before)
    except ValueError as exc:
        print(f"bad --before: {exc}", file=sys.stderr)
        return 1
    if args.batch_size < 1:
        print("--batch-size must be 1 or more", file=sys.stderr)
        return 1
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        user = user_by_address(session, args.address.strip())
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        mailbox = user.mailbox
        if mailbox is None:
            print(f"user has no mailbox: {user.primary_address}", file=sys.stderr)
            return 1
        mailbox_id, address = mailbox.id, user.primary_address
        plan = plan_empty(session, mailbox_id, before)
    mode = "APPLYING to" if args.apply else "DRY RUN on"
    if args.json:
        by_folder: dict[str, dict[str, int]] = {}
        for (path, kind), n in plan.items.items():
            by_folder.setdefault(path, {})[kind] = n
        report: dict[str, object] = {
            "address": address,
            "before": before.isoformat(),
            "apply": args.apply,
            "items_by_folder": by_folder,
            "items_total": len(plan.item_ids),
            "items_by_kind": {
                k: sum(n for (_p, kk), n in plan.items.items() if kk == k) for k in KINDS
            },
            "user_folders_removed": plan.folder_paths,
            "queued_outbound_removed": plan.queued_outbound,
            "items_kept": plan.survivors,
            "untouched_counts": dict(plan.kept),
        }
    else:
        print(f"{mode} {address} (items created before {before.isoformat()})")
        print("\n".join(empty_summary_lines(plan, apply=args.apply)))
    if not args.apply:
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print("nothing was written; add --apply to delete")
        return 0
    result = empty_mailbox(
        factory,
        mailbox_id,
        before,
        batch_size=args.batch_size,
        progress=(lambda m: print(m, file=sys.stderr)) if args.json else print,
    )
    if args.json:
        report["removed"] = {
            "items": result.removed_items,
            "folders": result.removed_folders,
            "outbound": result.removed_outbound,
            "epoch_rolled": result.new_epoch is not None,
        }
        print(json.dumps(report, indent=2))
    else:
        print(
            f"removed {result.removed_items} item(s), {result.removed_folders} folder(s), "
            f"{result.removed_outbound} queued send(s)"
        )
        if result.new_epoch and result.old_epoch:
            print(
                f"sync epoch {result.old_epoch[:8]} -> {result.new_epoch[:8]}: every EAS and EWS "
                f"client of {address} starts over; a held Ping notices at its next poll"
            )
    return 0


def cmd_repair_all_day(config: Config, args: argparse.Namespace) -> int:
    """Rewrite a mailbox's pre-date-model all-day events as the dates and zone they stand for.
    A dry run unless ``--apply``."""
    if args.limit < 0 or args.batch_size < 1:
        print("--limit must be 0 or more and --batch-size 1 or more", file=sys.stderr)
        return 1
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        user = user_by_address(session, args.address.strip())
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        mailbox = user.mailbox
        if mailbox is None:
            print(f"user has no mailbox: {user.primary_address}", file=sys.stderr)
            return 1
        mailbox_id, address = mailbox.id, user.primary_address
        folders = list(session.scalars(select(Folder).where(Folder.mailbox_id == mailbox_id)))
        try:
            folder_ids = repair_all_day.folder_ids_for(folders, args.folder or [])
        except LookupError as exc:
            print(f"no folder {exc.args[0]!r} in the mailbox of {address}", file=sys.stderr)
            return 1
    options = repair_all_day.Options(
        apply=args.apply, folders=folder_ids, limit=args.limit, batch_size=args.batch_size
    )
    print(
        f"{'APPLYING to' if options.apply else 'DRY RUN on'} {address}"
        + ("" if options.apply else " -- nothing is written; add --apply to write")
    )
    totals = repair_all_day.repair_mailbox(factory, mailbox_id, options, report=print)
    print("\n".join(repair_all_day.summary_lines(totals, options)))
    if options.apply and totals.changed:
        print("devices see each repaired event at their next sync (EAS Change, EWS Update)")
    return 1 if totals.errors else 0


def cmd_get_folder_permission(config: Config, args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    try:
        grantee = normalize_grantee(args.grantee)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    with session_scope(factory) as session:
        user = _lookup_user(session, args.address)
        if user is None:
            return 1
        folder = _lookup_folder(session, user, args.folder)
        if folder is None:
            return 1
        # Bare value on stdout: the SUT-control script returns this verbatim.
        print(get_folder_permission(session, folder, grantee=grantee))
    return 0


def cmd_set_folder_permission(config: Config, args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    try:
        access_rights = normalize_access_rights(args.access_rights)
        grantee = normalize_grantee(args.grantee)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    with session_scope(factory) as session:
        user = _lookup_user(session, args.address)
        if user is None:
            return 1
        folder = _lookup_folder(session, user, args.folder)
        if folder is None:
            return 1
        sharing.set_permission(session, user, args.folder, grantee, access_rights)
        print(
            f"set {args.folder} permission for grantee {grantee!r} "
            f"to {access_rights} on {user.primary_address}"
        )
    return 0


def _grantor_mailbox(session, address: str):  # noqa: ANN001, ANN202 - Session
    """The mailbox of the grantor user, or None (with a message)."""
    user = _lookup_user(session, address)
    if user is None:
        return None
    if user.mailbox is None:
        print(f"user has no mailbox: {user.primary_address}", file=sys.stderr)
        return None
    return user.mailbox


def cmd_add_delegate(config: Config, args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        mailbox = _grantor_mailbox(session, args.grantor)
        if mailbox is None:
            return 1
        grantee = _lookup_user(session, args.grantee)
        if grantee is None:
            return 1
        grantor = session.get(User, mailbox.owner_user_id)
        assert grantor is not None
        sharing.add_delegate(
            session,
            grantor,
            grantee,
            view_private_items=args.view_private_items,
            receive_copies=args.receive_copies,
            can_send_on_behalf=not args.no_send_on_behalf,
            can_impersonate=args.can_impersonate,
        )
        print(
            f"delegate {grantee.primary_address} on {args.grantor} "
            f"(send-on-behalf={not args.no_send_on_behalf}, impersonate={args.can_impersonate}, "
            f"view-private={args.view_private_items})"
        )
    return 0


def cmd_remove_delegate(config: Config, args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        mailbox = _grantor_mailbox(session, args.grantor)
        if mailbox is None:
            return 1
        grantee = _lookup_user(session, args.grantee)
        if grantee is None:
            return 1
        grantor = session.get(User, mailbox.owner_user_id)
        assert grantor is not None
        removed = sharing.drop_delegate(session, grantor, grantee)
        print(
            f"removed delegate {grantee.primary_address} from {args.grantor}"
            if removed
            else f"{grantee.primary_address} is not a delegate of {args.grantor}"
        )
    return 0


def cmd_list_delegates(config: Config, args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        mailbox = _grantor_mailbox(session, args.grantor)
        if mailbox is None:
            return 1
        grants = list_delegates(session, mailbox.id)
        if not grants:
            print("(no delegates)")
            return 0
        for grant in grants:
            grantee = session.get(User, grant.grantee_user_id)
            addr = (
                grantee.primary_address if grantee is not None else f"user:{grant.grantee_user_id}"
            )
            flags = (
                f"send-on-behalf={grant.can_send_on_behalf} impersonate={grant.can_impersonate} "
                f"view-private={grant.view_private_items} "
                f"receive-copies={grant.receive_copies_of_meeting_messages}"
            )
            print(f"{addr:<40} {flags}")
    return 0


def cmd_dmarc_report(config: Config, args: argparse.Namespace) -> int:
    """Summarise the DMARC aggregate reports in the report mailbox (read only): per reporting
    organisation and source IP, counts, SPF / DKIM alignment and disposition, and the sources that
    fail DMARC while using the domain."""
    if args.days < 1:
        print("--days must be 1 or more", file=sys.stderr)
        return 1
    factory, _engine = _factory(config)
    address = dmarc_reports.find_report_mailbox(
        factory, args.mailbox or config.dmarc_report_address
    )
    if address is None:
        print(
            "no report mailbox: pass --mailbox, set PYEXCHANGE_DMARC_REPORT_ADDRESS, or create "
            "dmarc-reports@<your domain> with: pyexchange-admin add-user dmarc-reports@<domain> "
            "--no-login",
            file=sys.stderr,
        )
        return 1
    now = datetime.now(UTC)
    since = now - timedelta(days=args.days) - dmarc_reports.RECEIVE_SLACK
    collected = dmarc_reports.collect(factory, address, since=since)
    summary = dmarc_reports.summarize(
        collected.reports, days=args.days, now=now, skipped=collected.unusable
    )
    if not args.no_dns:
        dmarc_reports.resolve_names(summary, dmarc_reports.reverse_name)
    if args.json:
        print(json.dumps(dmarc_reports.to_json(summary, mailbox=address), indent=2, sort_keys=True))
    else:
        print(dmarc_reports.render_text(summary, mailbox=address))
    return 0


def cmd_add_alias(config: Config, args: argparse.Namespace) -> int:
    factory, engine = _factory(config)
    ensure_schema_for(engine, config.migrations_dir)
    try:
        with session_scope(factory) as session:
            user = user_by_address(session, args.user)
            if user is None:
                print(f"no such user: {args.user}", file=sys.stderr)
                return 1
            domain = address_domain(args.address)
            new_domain = "" if has_domain(session, domain) else domain
            address, owner = aliases.add(session, user, args.address), user.primary_address
            if not _is_being_set_up(session):
                notices.alias_changed(
                    session,
                    user,
                    address,
                    added=True,
                    actor_address=audit.CLI_ACTOR,
                    new_domain=new_domain,
                )
    except accounts.AccountError as error:
        print(str(error), file=sys.stderr)
        return 1
    print(f"{address} is now an alias of {owner}")
    if not args.no_dns:
        warning = aliases.mx_warning(config, owner, address, dns_lookup)
        if warning:
            print(f"WARNING: {warning}", file=sys.stderr)
    print(
        "In effect for mail delivery and sending as it without a restart (the lookups read the "
        "database on every message; the HELO own-domain list refreshes within a minute)."
    )
    return 0


def cmd_remove_alias(config: Config, args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    try:
        with session_scope(factory) as session:
            holder = user_by_address(session, args.address.strip())
            removed = aliases.remove(session, args.address)
            print(f"removed alias {removed}")
            if holder is not None and not _is_being_set_up(session):
                notices.alias_changed(
                    session, holder, removed, added=False, actor_address=audit.CLI_ACTOR
                )
    except accounts.AccountError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


def cmd_list_aliases(config: Config, args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        query = select(UserAddress, User).join(User, User.id == UserAddress.user_id)
        if args.user:
            user = user_by_address(session, args.user)
            if user is None:
                print(f"no such user: {args.user}", file=sys.stderr)
                return 1
            query = query.where(User.id == user.id)
        rows = session.execute(query.order_by(UserAddress.address)).all()
        if not rows:
            print("(no aliases)")
            return 0
        for alias, user in rows:
            print(f"{alias.address:<40} -> {user.primary_address}")
    return 0


def cmd_dkim_keygen(_config: Config, args: argparse.Namespace) -> int:
    """Make a DKIM key for a mail domain and print the DNS record that publishes it (the private
    key is written to a 0600 file and never printed)."""
    try:
        key = generate_key(args.domain, args.selector, Path(args.dir))
    except KeygenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"wrote {key.path} (RSA-2048, mode 0600)")
    print()
    print("DNS: add this TXT record (the value is split into strings of 255 characters or less;")
    print("a DNS control panel that takes one value wants them joined with no space):")
    print(f"  name:  {key.txt_name}")
    print("  type:  TXT")
    print(f"  value: {' '.join(chr(34) + part + chr(34) for part in key.txt_strings)}")
    print()
    print("Server: add the key to PYEXCHANGE_DKIM_KEYS and restart (comma-separated entries):")
    print(f"  PYEXCHANGE_DKIM_KEYS=...,{key.domain}:{key.selector}:{key.path.resolve()}")
    print("Publish the TXT record BEFORE the restart: a signature that cannot be checked yet")
    print("counts as a DKIM failure at the receiver.")
    return 0


def cmd_grant_admin(config: Config, args: argparse.Namespace) -> int:
    """Make an account an admin (the recovery path: any account, no two-step needed)."""
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        user = roles.find_user(session, args.address)
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        changed = roles.grant_admin(session, user, strict=False)
        print(
            f"{user.primary_address} is now an admin"
            if changed
            else f"{user.primary_address} is already an admin"
        )
        if changed:
            _print_enrol_code(session, user)
        elif enrol.required(session, user):
            print("  it has no two-step sign-in: admin-enrol-code makes the code to set it up")
    return 0


def cmd_admin_enrol_code(config: Config, args: argparse.Namespace) -> int:
    """Print a one-time code that lets an admin without two-step set it up (valid one hour)."""
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        user = roles.find_user(session, args.address)
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        if not user.is_admin:
            print(f"{user.primary_address} is not an admin: it needs no code", file=sys.stderr)
            return 1
        if not enrol.required(session, user):
            print(f"{user.primary_address} already has two-step sign-in: it needs no code")
            return 0
        _print_enrol_code(session, user)
    return 0


def cmd_setup_url(config: Config, _args: argparse.Namespace) -> int:
    """Make a new first-run token (the old one stops working) and print how to use it."""
    from ..setup import announce, certificate, state, token

    factory, engine = _factory(config)
    ensure_schema_for(engine, config.migrations_dir)
    if config.setup_port is None or not state.setup_wanted(config, factory):
        print(
            "no setup is waiting: PYEXCHANGE_SETUP_PORT is unset, an account exists, or the "
            "setup is finished",
            file=sys.stderr,
        )
        return 1
    if config.state_dir is None:
        print("PYEXCHANGE_STATE_DIR is not set", file=sys.stderr)
        return 1
    cert = certificate.ensure_setup_certificate(config.state_dir)
    print(announce.announcement(config, token.mint(factory), cert.fingerprint))
    return 0


def cmd_tls_order(config: Config, args: argparse.Namespace) -> int:
    """Order the direct-TLS certificate now, for an install that has none (a restore, a move).

    The wizard orders the first certificate of a new install; the daily renewal renews one that
    exists. This orders one for the mail and webmail hosts and the ``autodiscover.<domain>`` of
    every mail domain whose DNS already leads here, answering Let's Encrypt's HTTP-01 challenge
    on the direct HTTP port itself, so run it with the server stopped and DNS pointing at this
    machine. The certificate is written where direct mode and the renewal read it."""
    import asyncio

    import aiohttp
    from aiohttp import web

    from .. import certrenewal
    from ..adminops.acme import (
        LETSENCRYPT_PRODUCTION,
        CertStore,
        ChallengeResponder,
        leaf_info,
        renew_if_due,
    )
    from ..store.models import MailDomain

    if config.state_dir is None:
        print("PYEXCHANGE_STATE_DIR is not set", file=sys.stderr)
        return 1
    factory, engine = _factory(config)
    ensure_schema_for(engine, config.migrations_dir)
    with session_scope(factory) as session:
        rows = session.query(MailDomain.name, MailDomain.mail_host, MailDomain.is_primary).all()
    primary_host = next((host for _n, host, primary in rows if primary and host), None)
    mail = (args.mail_host or config.helo_name or primary_host or "").strip().rstrip(".").lower()
    webmail = (args.webmail_host or config.direct_web_host or "").strip().rstrip(".").lower()
    if not mail or not webmail:
        print(
            "name the hosts: --mail-host / PYEXCHANGE_HELO_NAME and --webmail-host / "
            "PYEXCHANGE_DIRECT_WEB_HOST",
            file=sys.stderr,
        )
        return 1
    store = CertStore(config.state_dir / "tls")

    async def order() -> int:
        domains = [n for n, _h, _p in rows]
        resolve = certrenewal.resolve_addresses  # looked up now, so a test can stand in for DNS
        names = sorted(await certrenewal.wanted_names(frozenset({mail, webmail}), domains, resolve))
        responder = ChallengeResponder()
        app = web.Application()
        app.router.add_get("/.well-known/acme-challenge/{token}", responder.aiohttp_handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, port=config.direct_http_port).start()
        try:
            async with aiohttp.ClientSession() as http:
                issued = await renew_if_due(
                    store,
                    responder,
                    names,
                    directory_url=args.directory or LETSENCRYPT_PRODUCTION,
                    contact_email=args.email or None,
                    session=http,
                )
        finally:
            await runner.cleanup()
        chain = store.current_chain()
        assert chain is not None
        expires, have = leaf_info(chain)
        state = "issued" if issued is not None else "already in place"
        print(f"certificate {state} for {', '.join(sorted(have))}; valid until {expires:%Y-%m-%d}")
        print(f"  {store.chain_path}\n  {store.key_path}")
        if config.tls_cert != store.chain_path or config.tls_key != store.key_path:
            print(
                "  direct mode reads PYEXCHANGE_TLS_CERT / PYEXCHANGE_TLS_KEY: set them to the "
                "two paths above",
                file=sys.stderr,
            )
        return 0

    try:
        return asyncio.run(order())
    except Exception as exc:  # noqa: BLE001 - one message, not a traceback, for the operator
        print(f"the certificate could not be ordered: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def cmd_revoke_admin(config: Config, args: argparse.Namespace) -> int:
    """Take the admin role away; the last active admin is refused."""
    factory, _engine = _factory(config)
    try:
        with session_scope(factory) as session:
            user = roles.find_user(session, args.address)
            if user is None:
                print(f"no such user: {args.address}", file=sys.stderr)
                return 1
            changed = roles.revoke_admin(session, user)
            print(
                f"{user.primary_address} is no longer an admin"
                if changed
                else f"{user.primary_address} is not an admin"
            )
    except roles.RoleError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


def cmd_list_admins(config: Config, _args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        admins = roles.list_admins(session)
        if not admins:
            print("(no admins)")
            return 0
        for user in admins:
            state = "active" if user.is_active else "disabled"
            two_step = "two-step" if roles.has_two_step(session, user) else "no two-step"
            print(f"{user.id:>4}  {user.primary_address:<40} [{state}, {two_step}]")
    return 0


def _account_change(config: Config, address: str, change: Callable[[Session, User], str]) -> int:
    """Run one account change (disable / enable) on the user for ``address`` and print its line."""
    factory, _engine = _factory(config)
    try:
        with session_scope(factory) as session:
            user = roles.find_user(session, address)
            if user is None:
                print(f"no such user: {address}", file=sys.stderr)
                return 1
            print(change(session, user))
    except (accounts.AccountError, roles.RoleError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


def cmd_disable_user(config: Config, args: argparse.Namespace) -> int:
    """Stop an account signing in anywhere (mail still arrives); not the last admin."""

    def change(session: Session, user: User) -> str:
        if accounts.disable_user(session, user):
            return (
                f"{user.primary_address} is disabled: web sessions ended, no sign-in works; "
                "mail still arrives"
            )
        return f"{user.primary_address} is already disabled"

    return _account_change(config, args.address, change)


def cmd_enable_user(config: Config, args: argparse.Namespace) -> int:
    """Let a disabled account sign in again."""

    def change(session: Session, user: User) -> str:
        if accounts.enable_user(session, user):
            return f"{user.primary_address} can sign in again"
        return f"{user.primary_address} is not disabled"

    return _account_change(config, args.address, change)


def cmd_delete_user(config: Config, args: argparse.Namespace) -> int:
    """Delete a disabled account and everything of it (the address typed again to confirm)."""
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        user = roles.find_user(session, args.address)
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        user_id = user.id
    try:
        result = accounts.delete_user(
            factory,
            user_id,
            confirm_address=args.confirm,
            progress=lambda line: print(line, file=sys.stderr),
        )
    except (accounts.AccountError, roles.RoleError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(f"deleted {result.address}:")
    for line in result.sentences():
        print(f"  {line}")
    return 0


def cmd_settings_revert(config: Config, _args: argparse.Namespace) -> int:
    """Put the admin-edited settings back as they were before the last apply."""
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        if admin_settings.revert(session):
            print("settings restored to the values before the last apply")
            return 0
        print("no earlier settings were kept; nothing changed")
    return 0


def cmd_admin_allow_clear(config: Config, _args: argparse.Namespace) -> int:
    """Remove the admin panel's IP allow-list (when it locked the admins out)."""
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        if admin_settings.allow_list_clear(session):
            print("the admin allow-list is cleared (effective at the next restart)")
        else:
            print("no admin allow-list is stored")
    if admin_settings.env_locked("ADMIN_ALLOW_IPS"):
        print(
            "note: PYEXCHANGE_ADMIN_ALLOW_IPS is also set in the env file; edit it there",
            file=sys.stderr,
        )
    return 0


def cmd_list_users(config: Config, _args: argparse.Namespace) -> int:
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        users = session.scalars(select(User).order_by(User.primary_address)).all()
        if not users:
            print("(no users)")
            return 0
        for user in users:
            state = "active" if user.is_active else "disabled"
            print(f"{user.id:>4}  {user.primary_address:<40} {user.display_name!r} [{state}]")
    return 0


def cmd_web_sessions_revoke(config: Config, args: argparse.Namespace) -> int:
    """End web UI sessions (and sign-ins waiting for their second step): one user's, or everyone's.

    The address is the user's primary address or an alias. Exactly one of the address and
    ``--all`` is required. The browsers are signed out at their next request.
    """
    if bool(args.address) == bool(args.all):
        print("give an address or --all (not both)", file=sys.stderr)
        return 1
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        if args.all:
            rows = [*session.scalars(select(WebSession)), *session.scalars(select(WebPending))]
            for row in rows:
                session.delete(row)
            print(f"ended {len(rows)} web session(s) for all users")
            return 0
        user = user_by_address(session, args.address.strip())
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        ended = access.revoke_web_sessions(session, user)
        print(f"ended {ended} web session(s) for {user.primary_address}")
    return 0


def cmd_web_totp_reset(config: Config, args: argparse.Namespace) -> int:
    """Turn a user's web two-step sign-in off (lost phone and recovery codes) and end the user's
    web sessions and sign-ins waiting for their code. The address is the primary address or an
    alias. The user signs in with the password alone and can set two-step up again (or, when
    ``PYEXCHANGE_WEB_REQUIRE_TOTP`` is on, must)."""
    factory, _engine = _factory(config)
    with session_scope(factory) as session:
        user = user_by_address(session, args.address.strip())
        if user is None:
            print(f"no such user: {args.address}", file=sys.stderr)
            return 1
        was_on, ended = access.reset_two_step(session, user)
        state = "turned off" if was_on else "was not on"
        print(f"two-step sign-in {state} for {user.primary_address}; ended {ended} web session(s)")
        if was_on:
            print("  app passwords revoked. Devices use the account password until re-enrollment.")
        if user.is_admin:
            print(
                "  it is an admin: to set two-step up again it needs a code from admin-enrol-code"
            )
    return 0


def _add_password_options(parser: argparse.ArgumentParser) -> None:
    """``--password`` and ``--password-stdin`` (at most one) for a command that sets a password."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--password",
        help="password (prompted if omitted); visible to other local processes, so prefer "
        "--password-stdin",
    )
    group.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the password from one line of standard input (its line end is removed)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pyexchange-admin", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create database tables").set_defaults(func=cmd_init_db)

    p_add = sub.add_parser("add-user", help="create a user and mailbox")
    p_add.add_argument("address", help="primary SMTP address")
    _add_password_options(p_add)
    p_add.add_argument("--display-name")
    p_add.add_argument("--given-name")
    p_add.add_argument("--surname")
    p_add.add_argument(
        "--mailbox-type",
        choices=("User", "Room"),
        default="User",
        help="mailbox kind: User (default) or Room (a resource mailbox that "
        "auto-accepts meeting invites)",
    )
    p_add.add_argument(
        "--no-login",
        action="store_true",
        help="a mailbox that only receives mail (e.g. dmarc-reports@<domain>): its password is "
        "random and discarded, so nobody can sign in to it",
    )
    p_add.set_defaults(func=cmd_add_user)

    p_pw = sub.add_parser("set-password", help="change a user's password")
    p_pw.add_argument("address")
    _add_password_options(p_pw)
    p_pw.set_defaults(func=cmd_set_password)

    sub.add_parser("list-users", help="list users").set_defaults(func=cmd_list_users)

    p_off = sub.add_parser("disable-user", help="stop an account signing in (mail still arrives)")
    p_off.add_argument("address", help="the user's primary address or an alias")
    p_off.set_defaults(func=cmd_disable_user)

    p_on = sub.add_parser("enable-user", help="let a disabled account sign in again")
    p_on.add_argument("address", help="the user's primary address or an alias")
    p_on.set_defaults(func=cmd_enable_user)

    p_del = sub.add_parser(
        "delete-user", help="delete a DISABLED account and its mailbox, devices, rules and queue"
    )
    p_del.add_argument("address", help="the user's primary address or an alias")
    p_del.add_argument(
        "--confirm", required=True, help="the primary address again, exactly, to confirm"
    )
    p_del.set_defaults(func=cmd_delete_user)

    p_grant = sub.add_parser("grant-admin", help="make an account a web admin (any account)")
    p_grant.add_argument("address", help="the user's primary address or an alias")
    p_grant.set_defaults(func=cmd_grant_admin)

    p_enrol = sub.add_parser(
        "admin-enrol-code",
        help="print a one-time code for an admin without two-step to set it up (one hour)",
    )
    p_enrol.add_argument("address", help="the admin's primary address or an alias")
    p_enrol.set_defaults(func=cmd_admin_enrol_code)

    p_revoke = sub.add_parser(
        "revoke-admin", help="take the web admin role away (not from the last active admin)"
    )
    p_revoke.add_argument("address", help="the user's primary address or an alias")
    p_revoke.set_defaults(func=cmd_revoke_admin)

    sub.add_parser(
        "setup-url", help="first run: a new one-hour token for the setup wizard"
    ).set_defaults(func=cmd_setup_url)

    p_tls = sub.add_parser(
        "tls-order",
        help="direct TLS: order the certificate now (restore or move; server stopped, DNS here)",
    )
    p_tls.add_argument("--mail-host", default="", help="default: PYEXCHANGE_HELO_NAME")
    p_tls.add_argument("--webmail-host", default="", help="default: PYEXCHANGE_DIRECT_WEB_HOST")
    p_tls.add_argument("--email", default="", help="contact address for Let's Encrypt (optional)")
    p_tls.add_argument(
        "--directory", default="", help="ACME directory URL (default: Let's Encrypt)"
    )
    p_tls.set_defaults(func=cmd_tls_order)

    sub.add_parser("list-admins", help="list the web admins").set_defaults(func=cmd_list_admins)

    sub.add_parser(
        "settings-revert", help="restore the settings the admin panel kept before its last apply"
    ).set_defaults(func=cmd_settings_revert)
    sub.add_parser("admin-allow-clear", help="remove the admin panel's IP allow-list").set_defaults(
        func=cmd_admin_allow_clear
    )

    p_addal = sub.add_parser(
        "add-alias", help="give a user another address (it may be in another mail domain)"
    )
    p_addal.add_argument("user", help="the user's primary address (or an existing alias)")
    p_addal.add_argument("address", help="the new alias address")
    p_addal.add_argument(
        "--no-dns", action="store_true", help="do not check that the domain's MX points here"
    )
    p_addal.set_defaults(func=cmd_add_alias)

    p_rmal = sub.add_parser("remove-alias", help="remove an alias address")
    p_rmal.add_argument("address", help="the alias address")
    p_rmal.set_defaults(func=cmd_remove_alias)

    p_lsal = sub.add_parser("list-aliases", help="list alias addresses (of one user, or all)")
    p_lsal.add_argument("user", nargs="?", help="only this user's aliases")
    p_lsal.set_defaults(func=cmd_list_aliases)

    p_dkim = sub.add_parser(
        "dkim-keygen",
        help="make a DKIM signing key for a mail domain and print its DNS TXT record",
    )
    p_dkim.add_argument("domain", help="the mail domain the key signs for, e.g. example.net")
    p_dkim.add_argument("--selector", default="default", help="selector name (default: default)")
    p_dkim.add_argument(
        "--dir", default=".", help="directory for the key file <domain>.<selector>.pem (default: .)"
    )
    p_dkim.set_defaults(func=cmd_dkim_keygen)

    p_dmarc = sub.add_parser(
        "dmarc-report",
        help="summarise the DMARC aggregate reports received in the report mailbox (read only)",
    )
    p_dmarc.add_argument("--days", type=int, default=7, help="reports covering the last N days (7)")
    p_dmarc.add_argument(
        "--mailbox",
        help="the report mailbox (default: PYEXCHANGE_DMARC_REPORT_ADDRESS, else the one user "
        "named dmarc-reports@...)",
    )
    p_dmarc.add_argument("--json", action="store_true", help="machine-readable output")
    p_dmarc.add_argument(
        "--no-dns", action="store_true", help="do not look up reverse names of the source IPs"
    )
    p_dmarc.set_defaults(func=cmd_dmarc_report)

    p_dev = sub.add_parser(
        "remove-device",
        help="remove a user's device partnership(s) and their sync state",
    )
    p_dev.add_argument("address", help="the user's primary SMTP address")
    p_dev.add_argument(
        "--device-id",
        help="remove only this device partnership (default: all of the user's devices)",
    )
    p_dev.set_defaults(func=cmd_remove_device)

    p_reset = sub.add_parser(
        "reset-sync",
        help="make every client of one mailbox resync from scratch (rolls its sync epoch)",
    )
    p_reset.add_argument(
        "address", nargs="?", help="the mailbox owner's primary SMTP address (or an alias)"
    )
    p_reset.add_argument(
        "--all",
        action="store_true",
        help="every mailbox, instead of one address (the step after restoring a database backup)",
    )
    p_reset.set_defaults(func=cmd_reset_sync, reset_parser=p_reset)

    sub.add_parser(
        "check-folders",
        help="report mailboxes whose default folders (Inbox, Calendar, ...) are missing or moved",
    ).set_defaults(func=cmd_check_folders)

    p_blobs = sub.add_parser(
        "check-blobs",
        help="audit the blob store (read only): counts, references, sizes and lengths; "
        "exit 1 on a violation",
    )
    p_blobs.add_argument(
        "--deep",
        action="store_true",
        help="also hash every blob's bytes again and compare with its SHA-256 (reads all of them)",
    )
    p_blobs.add_argument(
        "--compare-legacy",
        action="store_true",
        help="also hold every row that is in both forms to exactly its legacy bytes (I7: the soak "
        "week between the backfill and the release)",
    )
    p_blobs.set_defaults(func=cmd_check_blobs)

    p_repair_blobs = sub.add_parser(
        "repair-blobs",
        help="recount blob.refs from the references (a dry run unless --apply); names what a "
        "recount does not mend; deletes nothing",
    )
    p_repair_blobs.add_argument(
        "--apply", action="store_true", help="write the recount (the default only reports it)"
    )
    p_repair_blobs.set_defaults(func=cmd_repair_blobs)

    p_store = sub.add_parser(
        "store-blobs",
        help="the backfill: move every message and file still in the legacy columns into the blob "
        "store, online, keeping the legacy bytes; --release-legacy empties them afterwards",
    )
    p_store.add_argument(
        "--dry-run",
        action="store_true",
        help="read, split, hash, join and compare every row, and write nothing",
    )
    p_store.add_argument(
        "--verify",
        action="store_true",
        help="only compare: every row in both forms against its legacy bytes (I7)",
    )
    p_store.add_argument(
        "--pause",
        type=float,
        default=50.0,
        metavar="MS",
        help="milliseconds between two slices, so that the server's writers get the lock "
        "(default 50)",
    )
    p_store.add_argument(
        "--release-legacy",
        action="store_true",
        help="DESTRUCTIVE: empty the legacy columns of rows whose new form joins to exactly them; "
        "needs --i-have-a-fresh-backup",
    )
    p_store.add_argument(
        "--i-have-a-fresh-backup",
        dest="backup",
        metavar="FILE",
        help="the backup file the release checks: it must exist, be a database that holds every "
        "legacy byte to be released, and not be older than the last conversion",
    )
    p_store.set_defaults(func=cmd_store_blobs)

    p_unshare = sub.add_parser(
        "unshare-blobs",
        help="the inverse of store-blobs, for a code rollback: write the legacy form back from the "
        "store and clear the new form (service stopped; see docs/operations.md, Rolling back "
        "across the blob store)",
    )
    p_unshare.add_argument(
        "--dry-run", action="store_true", help="read every row's new form and write nothing"
    )
    p_unshare.add_argument(
        "--keep-blobs",
        action="store_true",
        help="leave the blobs nothing refers to as garbage (the default deletes them)",
    )
    p_unshare.add_argument(
        "--pause", type=float, default=50.0, metavar="MS", help="milliseconds between two slices"
    )
    p_unshare.set_defaults(func=cmd_unshare_blobs)

    p_reparse = sub.add_parser(
        "reparse-mail",
        help="re-read the stored MIME of received mail delivered before the B1 parser fix "
        "(dry run unless --apply)",
    )
    p_reparse.add_argument("address", help="the mailbox owner's primary SMTP address (or an alias)")
    p_reparse.add_argument(
        "--apply", action="store_true", help="write the changes (the default only reports them)"
    )
    p_reparse.add_argument(
        "--prune-stale",
        action="store_true",
        help="also delete attachment rows only the OLD parser made and the new one does not "
        "(the 0-byte multipart phantom); by default they are left and reported",
    )
    p_reparse.add_argument(
        "--folder",
        action="append",
        help="only this folder (a role such as inbox/junk/deleted, or a display name); repeatable",
    )
    p_reparse.add_argument("--since", help="only mail received on/after this date (ISO, UTC)")
    p_reparse.add_argument("--before", help="only mail received before this date (ISO, UTC)")
    p_reparse.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"most changed messages per run, 0 = no limit (default {DEFAULT_LIMIT}); run again "
        "for the rest",
    )
    p_reparse.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"messages per read/write transaction (default {DEFAULT_BATCH_SIZE})",
    )
    p_reparse.set_defaults(func=cmd_reparse_mail)

    p_empty = sub.add_parser(
        "empty-mailbox",
        help="delete every item created before --before (and the user folders left empty); "
        "sends nothing; dry run unless --apply",
    )
    p_empty.add_argument("address", help="the mailbox owner's primary SMTP address (or an alias)")
    p_empty.add_argument(
        "--before",
        required=True,
        help="only items CREATED on the server before this instant (ISO-8601, UTC if no zone)",
    )
    p_empty.add_argument("--apply", action="store_true", help="delete (default is a dry run)")
    p_empty.add_argument("--json", action="store_true", help="print a JSON report")
    p_empty.add_argument(
        "--batch-size", type=int, default=EMPTY_BATCH_SIZE, help="items per short transaction"
    )
    p_empty.set_defaults(func=cmd_empty_mailbox)

    p_repair = sub.add_parser(
        "repair-all-day",
        help="rewrite all-day events stored before the date model (a Mac's local-midnight "
        "instants) as their dates and zone (dry run unless --apply)",
    )
    p_repair.add_argument("address", help="the mailbox owner's primary SMTP address (or an alias)")
    p_repair.add_argument(
        "--apply", action="store_true", help="write the changes (the default only reports them)"
    )
    p_repair.add_argument(
        "--folder",
        action="append",
        help="only this folder (a role such as calendar, or a display name); repeatable",
    )
    p_repair.add_argument(
        "--limit",
        type=int,
        default=repair_all_day.DEFAULT_LIMIT,
        help=f"most events repaired per run, 0 = no limit (default {repair_all_day.DEFAULT_LIMIT})",
    )
    p_repair.add_argument(
        "--batch-size",
        type=int,
        default=repair_all_day.DEFAULT_BATCH_SIZE,
        help=f"events per read/write transaction (default {repair_all_day.DEFAULT_BATCH_SIZE})",
    )
    p_repair.set_defaults(func=cmd_repair_all_day)

    folder_roles = [role.value for role in SpecialFolder]

    p_getperm = sub.add_parser(
        "get-folder-permission",
        help="print a grantee's access-rights role on a mailbox folder",
    )
    p_getperm.add_argument("address", help="the mailbox owner's primary SMTP address")
    p_getperm.add_argument(
        "--folder",
        choices=folder_roles,
        default=SpecialFolder.CALENDAR.value,
        help="well-known folder role (default: calendar)",
    )
    p_getperm.add_argument(
        "--grantee",
        default="Default",
        help="\"Default\" (the folder's Default principal) or another user's SMTP address",
    )
    p_getperm.set_defaults(func=cmd_get_folder_permission)

    p_setperm = sub.add_parser(
        "set-folder-permission",
        help="set a grantee's access-rights role on a mailbox folder",
    )
    p_setperm.add_argument("address", help="the mailbox owner's primary SMTP address")
    p_setperm.add_argument(
        "access_rights",
        help='Exchange role name, e.g. "None", "AvailabilityOnly", "Reviewer", "Editor"',
    )
    p_setperm.add_argument(
        "--folder",
        choices=folder_roles,
        default=SpecialFolder.CALENDAR.value,
        help="well-known folder role (default: calendar)",
    )
    p_setperm.add_argument(
        "--grantee",
        default="Default",
        help="\"Default\" (the folder's Default principal) or another user's SMTP address",
    )
    p_setperm.set_defaults(func=cmd_set_folder_permission)

    p_adddel = sub.add_parser(
        "add-delegate",
        help="grant a delegate on a mailbox (folder levels via set-folder-permission)",
    )
    p_adddel.add_argument("grantor", help="the mailbox owner's primary SMTP address")
    p_adddel.add_argument("grantee", help="the delegate's primary SMTP address")
    p_adddel.add_argument("--view-private-items", action="store_true")
    p_adddel.add_argument(
        "--receive-copies", action="store_true", help="receive copies of meeting messages"
    )
    p_adddel.add_argument(
        "--no-send-on-behalf", action="store_true", help="deny send-on-behalf (granted by default)"
    )
    p_adddel.add_argument(
        "--can-impersonate", action="store_true", help="allow ExchangeImpersonation of the grantor"
    )
    p_adddel.set_defaults(func=cmd_add_delegate)

    p_rmdel = sub.add_parser("remove-delegate", help="revoke a delegate grant on a mailbox")
    p_rmdel.add_argument("grantor", help="the mailbox owner's primary SMTP address")
    p_rmdel.add_argument("grantee", help="the delegate's primary SMTP address")
    p_rmdel.set_defaults(func=cmd_remove_delegate)

    p_lsdel = sub.add_parser("list-delegates", help="list a mailbox's delegates")
    p_lsdel.add_argument("grantor", help="the mailbox owner's primary SMTP address")
    p_lsdel.set_defaults(func=cmd_list_delegates)

    p_websess = sub.add_parser(
        "web-sessions-revoke",
        help="sign a user (or everyone) out of the web UI (webmail)",
    )
    p_websess.add_argument("address", nargs="?", help="the user's primary address or an alias")
    p_websess.add_argument("--all", action="store_true", help="every user's web sessions")
    p_websess.set_defaults(func=cmd_web_sessions_revoke)

    p_webtotp = sub.add_parser(
        "web-totp-reset",
        help="turn two-step off, revoke app passwords and sign the user out of the web UI",
    )
    p_webtotp.add_argument("address", help="the user's primary address or an alias")
    p_webtotp.set_defaults(func=cmd_web_totp_reset)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = admin_settings.config_from_database(Config.from_env())
    with pushhook.during_a_command(config):
        return int(args.func(config, args))


if __name__ == "__main__":
    raise SystemExit(main())
