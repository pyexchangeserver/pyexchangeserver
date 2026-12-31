"""``pyexchange-admin reparse-mail`` -- mail delivered before the parser read nested parts.

Mail that arrived before that (``content/mime.py`` walks the whole MIME tree) holds the attachment
rows, body and preview the OLD parser made of it, though ``Item.mime_blob`` is intact. The command
reads the stored MIME again with the code delivery runs and reconciles the item. This file pins

* the reconcile on pre-B1-shaped items (the rows the old parser wrote are built by hand, from
  ``git show fb7359a:src/pyexchangeserver/content/mime.py``): rows that match are KEPT with their
  ids, the missing ones are added with fresh ordinals, the body/preview of an untouched item come up
  to date, and nothing a client set moves;
* what is out of scope (authored mail, S/MIME, meeting messages) and what is never undone (a
  client-removed attachment, a TNEF-extracted file, an edited body);
* dry run by default, ``--apply`` writes, a second ``--apply`` changes nothing;
* that clients SEE the change: one EAS ``Change`` carrying the new ``airsyncbase:Attachments`` and
  one EWS ``Update`` (every response here is XSD-validated by the suite's schema hook).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import tnef_builder as tb
from mime_fixtures import _JPEG, _PDF, _PNG, binary, message, multipart, text
from pyexchangeserver.admin.cli import build_parser, main
from pyexchangeserver.compose import TNEF_MARKER, served_mime
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as EasElement
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    Mailbox,
    RecipientType,
    SpecialFolder,
    User,
    create_db_engine,
    create_folder,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ALICE = "alice@example.com"
PRE_B1_PNG_CID = "logo@sender"


class Env(NamedTuple):
    url: str
    factory: sessionmaker[Session]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    url = f"sqlite+pysqlite:///{tmp_path / 'reparse.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return Env(url, factory)


# --------------------------------------------------------------------------- #
# Messages: the shapes the new parser started to read, and the rows the old parser made of them
# --------------------------------------------------------------------------- #

HTML_HELLO = "<html><body><p>hello</p></body></html>"
HTML_BYE = "<html><body><p>bye</p></body></html>"


def apple_split() -> bytes:
    """Apple Mail: alternative(plain, mixed(html, pdf, html)) -- the old parser found no PDF and cut
    the HTML after the first chunk."""
    return message(
        multipart(
            "alternative",
            text("plain", "hello\n\nbye\n"),
            multipart(
                "mixed",
                text("html", HTML_HELLO),
                binary("application/pdf", _PDF, name="report.pdf", disposition="inline"),
                text("html", HTML_BYE),
            ),
        )
    )


def forwarded() -> bytes:
    """mixed(note, message/rfc822): the old parser named the forwarded message "attachment"."""
    return message(
        multipart(
            "mixed",
            text("plain", "see below"),
            "Content-Type: message/rfc822\r\n\r\n"
            "Subject: Budget\r\nFrom: a@b.example\r\n\r\nhi\r\n",
        )
    )


def gmail_inline() -> bytes:
    """mixed(related(alternative, png), pdf): the old parser found the pdf only."""
    return message(
        multipart(
            "mixed",
            multipart(
                "related",
                multipart(
                    "alternative",
                    text("plain", "logo below\n"),
                    text("html", f'<p>logo</p><img src="cid:{PRE_B1_PNG_CID}">'),
                ),
                binary(
                    "image/png", _PNG, name="logo.png", disposition="inline", cid=PRE_B1_PNG_CID
                ),
            ),
            binary("application/pdf", _PDF, name="terms.pdf", disposition="attachment"),
        )
    )


def nested_mixed() -> bytes:
    """mixed(mixed(note, pdf)): the old parser listed the inner container as a 0-byte attachment
    and never saw the PDF."""
    return message(
        multipart(
            "mixed",
            multipart(
                "mixed",
                text("plain", "x"),
                binary("application/pdf", _PDF, name="inner.pdf", disposition="attachment"),
            ),
        )
    )


def single_part_pdf() -> bytes:
    return message(binary("application/pdf", _PDF, name="only.pdf", disposition="attachment"))


def forwarded_row() -> OldRow:
    """The row the old parser wrote for ``forwarded()``: the forwarded message under the name
    "attachment"."""
    from pyexchangeserver.content.mime import parse_message

    return OldRow("attachment", "message/rfc822", parse_message(forwarded()).attachments[0].content)


def terms_row() -> OldRow:
    """The row the old parser wrote for ``gmail_inline()``: the PDF only (the logo sits inside a
    multipart/related it never opened)."""
    return OldRow("terms.pdf", "application/pdf", _PDF)


def plain_mail(body: str = "just words") -> bytes:
    return message(text("plain", body))


@dataclass
class OldRow:
    """An attachment row as the old parser wrote it."""

    name: str
    content_type: str
    content: bytes
    content_id: str | None = None
    is_inline: bool = False


@dataclass
class State:
    """One stored message as a test looks at it."""

    item_id: int
    mid: int
    change_number: int
    folder: str
    subject: str
    is_read: bool
    body: str
    native_body_type: int
    preview: str
    blob: bytes
    rows: list[
        tuple[int, int, str, str, str | None, bool, int]
    ]  # id, number, name, type, cid, inline, size
    properties: list[str]
    recipients: list[tuple[int, str, str]]

    @property
    def names(self) -> list[str]:
        return [r[2] for r in self.rows]


def put(
    env: Env,
    raw: bytes,
    *,
    role: SpecialFolder = SpecialFolder.INBOX,
    folder_name: str | None = None,
    old_rows: Sequence[OldRow] | None = (),
    drop_marker: bool = False,
    **fields: object,
) -> int:
    """Deliver ``raw`` (today's code) and then put the item into the state an old build left it in:
    ``old_rows`` replace its attachment rows (``None`` keeps the ones delivery wrote); ``fields``
    set item columns (body, native_body_type, body_preview, subject, is_read, ...)."""
    with session_scope(env.factory) as session:
        mailbox = session.scalar(
            select(Mailbox)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == ALICE)
        )
        assert mailbox is not None
        folder = None
        if folder_name is not None:
            parent = next(f for f in mailbox.folders if f.special_role == SpecialFolder.ROOT.value)
            folder = create_folder(
                session, mailbox_id=mailbox.id, parent_fid=parent.fid, display_name=folder_name
            )
        item = deliver(session, mailbox, raw, folder_role=role, folder=folder)
        if old_rows is not None:
            item.attachments.clear()
            session.flush()
            for number, old in enumerate(old_rows):
                item.attachments.append(
                    Attachment(
                        attach_number=number,
                        name=old.name,
                        content_type=old.content_type,
                        content_id=old.content_id,
                        is_inline=old.is_inline,
                        content=old.content,
                        size=len(old.content),
                    )
                )
        if drop_marker:
            item.properties[:] = [p for p in item.properties if p.prop_key != TNEF_MARKER]
        for name, value in fields.items():
            setattr(item, name, value)
        session.flush()
        return item.mid


def read(env: Env, mid: int) -> State:
    with session_scope(env.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        folder = session.get(Folder, item.folder_id)
        assert folder is not None
        return State(
            item_id=item.id,
            mid=item.mid,
            change_number=item.change_number,
            folder=folder.special_role or folder.display_name,
            subject=item.subject,
            is_read=item.is_read,
            body=item.body or "",
            native_body_type=item.native_body_type or 0,
            preview=item.body_preview or "",
            blob=item.mime_blob or b"",
            rows=[
                (a.id, a.attach_number, a.name, a.content_type, a.content_id, a.is_inline, a.size)
                for a in sorted(item.attachments, key=lambda a: a.attach_number)
            ],
            properties=sorted(p.prop_key for p in item.properties),
            recipients=[
                (int(r.recipient_type), r.email_address, r.display_name) for r in item.recipients
            ],
        )


def everything(env: Env) -> list[State]:
    with session_scope(env.factory) as session:
        mids = list(session.scalars(select(Item.mid).order_by(Item.id)))
    return [read(env, mid) for mid in mids]


def reparse(*argv: str) -> int:
    return main(["reparse-mail", ALICE, *argv])


# --------------------------------------------------------------------------- #
# The command
# --------------------------------------------------------------------------- #


def test_it_is_a_registered_subcommand() -> None:
    args = build_parser().parse_args(["reparse-mail", ALICE])
    assert args.command == "reparse-mail"
    assert args.apply is False and args.prune_stale is False  # a dry run unless told otherwise


def test_an_unknown_user_a_bad_date_and_an_unknown_folder_are_refused(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["reparse-mail", "nobody@example.com"]) == 1
    assert "no such user" in capsys.readouterr().err
    assert reparse("--since", "last tuesday") == 1
    assert "bad date" in capsys.readouterr().err
    assert reparse("--folder", "no-such-folder") == 1
    assert "no folder 'no-such-folder'" in capsys.readouterr().err


def test_the_user_may_be_named_by_an_alias_or_in_other_case(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    put(env, apple_split(), old_rows=[])
    assert main(["reparse-mail", " ALICE@Example.com "]) == 0
    assert "DRY RUN on alice@example.com" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Dry run, apply, idempotence
# --------------------------------------------------------------------------- #


def test_a_dry_run_reports_what_would_change_and_writes_nothing(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    mid = put(
        env,
        apple_split(),
        old_rows=[],
        body=HTML_HELLO,
        native_body_type=2,
        body_preview="hello bye",
    )
    before = everything(env)

    assert reparse() == 0

    out = capsys.readouterr().out
    assert "DRY RUN" in out and "nothing is written" in out
    assert f"mid {mid}" in out
    assert "+ attachment 'report.pdf' (application/pdf" in out
    assert "HasAttachments false -> true" in out
    assert "body html" in out and "chars ->" in out
    assert "1 message(s) read, 1 would be changed" in out
    assert "1 attachment row(s) added" in out
    assert everything(env) == before  # not a byte, not a change number


def test_apply_adds_the_missing_attachment_and_joins_the_cut_body(env: Env) -> None:
    mid = put(
        env,
        apple_split(),
        old_rows=[],
        body=HTML_HELLO,
        native_body_type=2,
        body_preview="hello bye",
        is_read=True,
    )
    before = read(env, mid)

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.names == ["report.pdf"]
    assert after.rows[0][1] == 0 and after.rows[0][3] == "application/pdf"
    assert after.rows[0][4:] == (None, False, len(_PDF))  # an "inline" PDF with no Content-ID
    assert "hello" in after.body and "bye" in after.body  # the text after the PDF is back
    assert after.native_body_type == 2
    assert after.change_number > before.change_number  # clients will see it
    # what a client set, and the message itself, are untouched
    assert after.is_read is True
    assert (after.blob, after.item_id, after.mid, after.folder) == (
        before.blob,
        before.item_id,
        before.mid,
        before.folder,
    )


def test_a_second_apply_changes_nothing(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    put(env, apple_split(), old_rows=[], body=HTML_HELLO, native_body_type=2)
    put(env, forwarded(), old_rows=[forwarded_row()])
    put(env, nested_mixed(), old_rows=[OldRow("attachment", "multipart/mixed", b"")])
    assert reparse("--apply") == 0
    first = everything(env)
    capsys.readouterr()

    assert reparse("--apply") == 0

    out = capsys.readouterr().out
    assert "0 changed" in out
    assert everything(env) == first  # same rows, same change numbers
    assert reparse("--apply", "--prune-stale") == 0  # the phantom goes once; then it is quiet
    again = everything(env)
    assert reparse("--apply", "--prune-stale") == 0
    assert everything(env) == again


def test_mail_delivered_by_todays_code_is_already_right(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    for raw in (apple_split(), gmail_inline(), forwarded(), nested_mixed(), single_part_pdf()):
        put(env, raw, old_rows=None)  # the rows delivery wrote
    before = everything(env)

    assert reparse("--apply") == 0

    assert "5 message(s) read, 0 changed, 5 already right" in capsys.readouterr().out
    assert everything(env) == before


# --------------------------------------------------------------------------- #
# Rows: kept with their ids, renamed, added, left alone, pruned
# --------------------------------------------------------------------------- #


def test_a_row_the_new_parse_also_has_keeps_its_id_and_ordinal(env: Env) -> None:
    """gmail_inline: the old parser found terms.pdf (row 0) and missed the inline logo."""
    mid = put(env, gmail_inline(), old_rows=[terms_row()])
    before = read(env, mid)

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.rows[0] == before.rows[0]  # the very same row: id, ordinal, name, size
    assert [(r[1], r[2], r[4], r[5]) for r in after.rows[1:]] == [
        (1, "logo.png", PRE_B1_PNG_CID, True)
    ]


def test_a_forwarded_message_is_renamed_in_place(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    mid = put(env, forwarded(), old_rows=[forwarded_row()])
    before = read(env, mid)

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert [(r[0], r[1], r[2], r[3]) for r in after.rows] == [
        (before.rows[0][0], 0, "Budget.eml", "message/rfc822")
    ]
    assert after.rows[0][6] == before.rows[0][6]  # the same bytes
    out = capsys.readouterr().out
    assert "~ attachment #0 'attachment': name 'attachment' -> 'Budget.eml'" in out


@pytest.mark.parametrize("name", ["Budget.eml", "attachment"])
def test_a_forwarded_message_an_earlier_version_stored_is_not_added_beside_itself(
    env: Env, name: str
) -> None:
    """The bytes of a forwarded message are the server's own writing of it, and versions up to
    0.1.7 wrote a long id in it as encoded words (these are the bytes 0.1.7 stored for ``raw``):
    they are not the bytes of today's reading."""
    ident = f"<{'a' * 70}@b.example>"
    raw = message(
        multipart(
            "mixed",
            multipart(
                "mixed",
                text("plain", "see below"),
                "Content-Type: message/rfc822\r\n\r\n"
                f"Subject: Budget\r\nFrom: a@b.example\r\nIn-Reply-To: {ident}\r\n\r\nhi\r\n",
            ),
        )
    )
    encoded = f"=?utf-8?q?=3C{'a' * 50}?=\n =?utf-8?q?{'a' * 20}=40b=2Eexample=3E?="
    content = f"Subject: Budget\nFrom: a@b.example\nIn-Reply-To: {encoded}\n\nhi"
    mid = put(env, raw, old_rows=[OldRow(name, "message/rfc822", content.encode())])
    (before,) = read(env, mid).rows

    assert reparse("--apply") == 0

    (after,) = read(env, mid).rows
    assert (after[0], after[1], after[6]) == (before[0], before[1], before[6])  # the same row
    assert after[2] == "Budget.eml"


def test_the_phantom_container_row_is_kept_unless_pruning(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """The old parser listed a 0-byte multipart/mixed for mixed(mixed(...)); the new one does
    not."""
    mid = put(env, nested_mixed(), old_rows=[OldRow("attachment", "multipart/mixed", b"")])
    phantom_id = read(env, mid).rows[0][0]

    assert reparse("--apply") == 0

    out = capsys.readouterr().out
    kept = read(env, mid)
    assert [r[2] for r in kept.rows] == ["attachment", "inner.pdf"]  # phantom stays, pdf added
    assert kept.rows[0][0] == phantom_id
    assert kept.rows[1][1] == 1
    assert "is an artifact of the old parser (--prune-stale removes it)" in out
    assert "1 attachment row(s) only the old parser made were left in place" in out

    assert reparse("--apply", "--prune-stale") == 0

    pruned = read(env, mid)
    assert pruned.names == ["inner.pdf"]
    assert pruned.rows[0][1] == 1  # the ordinal is the same: ids of kept rows never move


def test_an_ordinal_of_a_pruned_row_is_not_given_to_a_new_one(env: Env) -> None:
    mid = put(
        env,
        nested_mixed(),
        old_rows=[OldRow("attachment", "multipart/mixed", b"")],
    )

    assert reparse("--apply", "--prune-stale") == 0

    # the phantom was ordinal 0, the PDF is 1 (assigned before 0 was freed)
    assert [(r[1], r[2]) for r in read(env, mid).rows] == [(1, "inner.pdf")]


def test_a_row_neither_parser_accounts_for_is_left_alone(env: Env) -> None:
    """A client's own attachment (EWS CreateAttachment on a received note) is not in the MIME."""
    mid = put(
        env,
        gmail_inline(),
        old_rows=[terms_row(), OldRow("mine.txt", "text/plain", b"added by the client")],
    )

    assert reparse("--apply", "--prune-stale") == 0

    names = read(env, mid).names
    assert names[:2] == ["terms.pdf", "mine.txt"]
    assert "logo.png" in names


def test_an_attachment_a_client_removed_is_not_put_back(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """mixed(note, a.pdf, b.pdf, mixed(c.pdf)): the old parser found a.pdf and b.pdf. A client
    deleted b.pdf; c.pdf was never seen. The re-read adds c.pdf and leaves b.pdf out."""
    other = b"%PDF-1.4 other"
    third = b"%PDF-1.4 third"
    raw = message(
        multipart(
            "mixed",
            text("plain", "x"),
            binary("application/pdf", _PDF, name="a.pdf", disposition="attachment"),
            binary("application/pdf", other, name="b.pdf", disposition="attachment"),
            multipart(
                "mixed", binary("application/pdf", third, name="c.pdf", disposition="attachment")
            ),
        )
    )
    mid = put(env, raw, old_rows=[OldRow("a.pdf", "application/pdf", _PDF)])

    assert reparse("--apply") == 0

    assert read(env, mid).names == ["a.pdf", "c.pdf"]
    assert "b.pdf' was removed by a client; not put back" in capsys.readouterr().out


def test_identical_files_are_paired_one_to_one(env: Env) -> None:
    """The same image attached twice under two names: each row stands for one of them."""
    raw = message(
        multipart(
            "mixed",
            text("plain", "x"),
            binary("image/png", _PNG, name="one.png", disposition="attachment"),
            binary("image/png", _PNG, name="two.png", disposition="attachment"),
        )
    )
    mid = put(
        env,
        raw,
        old_rows=[OldRow("two.png", "image/png", _PNG), OldRow("one.png", "image/png", _PNG)],
    )
    before = read(env, mid)

    assert reparse("--apply") == 0

    assert read(env, mid) == before  # nothing to do: each row matched its own name


def test_the_inline_flag_follows_the_content_id_rule(env: Env) -> None:
    """The old parser said inline for any 'inline' disposition; now it needs a Content-ID."""
    raw = message(
        multipart(
            "mixed",
            text("plain", "x"),
            binary("image/jpeg", _JPEG, name="p.jpg", disposition="inline"),
        )
    )
    mid = put(env, raw, old_rows=[OldRow("p.jpg", "image/jpeg", _JPEG, is_inline=True)])
    before = read(env, mid)

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.rows[0][0] == before.rows[0][0]
    assert after.rows[0][5] is False
    assert after.change_number > before.change_number


# --------------------------------------------------------------------------- #
# Body, preview, subject, names
# --------------------------------------------------------------------------- #


def test_an_html_only_mails_preview_stops_leaking_the_style_block(env: Env) -> None:
    raw = message(
        text(
            "html",
            "<html><head><style>p{color:red}</style></head><body><p>Real words</p></body></html>",
        )
    )
    mid = put(env, raw, old_rows=[], body_preview="p{color:red} Real words")
    before = read(env, mid)

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.preview == "Real words"
    assert after.body == before.body  # the stored body already was the message's
    assert after.change_number > before.change_number


def test_a_body_a_client_edited_is_left_alone_but_the_attachments_still_come(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    mid = put(
        env,
        apple_split(),
        old_rows=[],
        body="<p>edited over EWS</p>",
        native_body_type=2,
        body_preview="edited over EWS",
    )

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.body == "<p>edited over EWS</p>" and after.preview == "edited over EWS"
    assert after.names == ["report.pdf"]
    assert "neither the old nor the new reading (edited?); left alone" in capsys.readouterr().out


def test_replacement_characters_in_a_subject_and_a_name_are_repaired(env: Env) -> None:
    head = (
        b"From: "
        + "张三".encode("gb2312")
        + b" <zhang@example.cn>\r\nTo: alice@example.com\r\nSubject: "
        + "季度报告".encode("gb2312")
        + b"\r\nMessage-ID: <gb@example.cn>\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: text/plain; charset="gb2312"\r\n'
        b"Content-Transfer-Encoding: 8bit\r\n\r\n" + "你好".encode("gb2312") + b"\r\n"
    )
    mid = put(env, head, old_rows=[], subject="\N{REPLACEMENT CHARACTER}" * 6)
    with session_scope(env.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        for recipient in item.recipients:
            if recipient.recipient_type == RecipientType.ORIG:
                recipient.display_name = "\N{REPLACEMENT CHARACTER}" * 4

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.subject == "季度报告"
    assert (int(RecipientType.ORIG), "zhang@example.cn", "张三") in after.recipients


def test_a_subject_without_replacement_characters_is_never_rewritten(env: Env) -> None:
    mid = put(env, plain_mail(), old_rows=[], subject="A client renamed this")
    before = read(env, mid)

    assert reparse("--apply") == 0

    assert read(env, mid) == before


# --------------------------------------------------------------------------- #
# Scope: what is skipped
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "role", [SpecialFolder.DRAFTS, SpecialFolder.OUTBOX, SpecialFolder.SENT], ids=lambda r: r.value
)
def test_authored_folders_are_skipped(
    env: Env, capsys: pytest.CaptureFixture[str], role: SpecialFolder
) -> None:
    mid = put(env, apple_split(), role=role, old_rows=[])
    before = read(env, mid)

    assert reparse("--apply") == 0

    assert read(env, mid) == before
    assert f"skipped 1: authored here ({role.value})" in capsys.readouterr().out


def test_signed_mail_is_skipped(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    signed = message(
        multipart(
            "signed",
            text("plain", "signed words"),
            binary(
                "application/pkcs7-signature", b"sig", name="smime.p7s", disposition="attachment"
            ),
            params='; protocol="application/pkcs7-signature"; micalg=sha-256',
        )
    )
    mid = put(env, signed, old_rows=[])
    before = read(env, mid)

    assert reparse("--apply") == 0

    assert read(env, mid) == before
    assert "skipped 1: S/MIME (signed or encrypted)" in capsys.readouterr().out


def test_meeting_messages_and_the_calendar_are_skipped(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    from imip_shapes import outlook_mail

    mid = put(env, outlook_mail(ALICE, uid="bf-meeting-1@outlook.example"), old_rows=None)
    with session_scope(env.factory) as session:
        invite = session.scalar(select(Item).where(Item.mid == mid))
        assert invite is not None
        assert invite.message_class.startswith("IPM.Schedule.Meeting")
    before = everything(env)  # the invite and the tentative appointment it placed
    assert len(before) == 2

    assert reparse("--apply") == 0

    assert everything(env) == before
    assert "skipped 2: not a plain mail note" in capsys.readouterr().out


def test_a_message_without_stored_mime_is_skipped(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    mid = put(env, plain_mail(), old_rows=[])
    with session_scope(env.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        item.mime_blob = None

    assert reparse("--apply") == 0

    assert "skipped 1: no stored MIME" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Scope: folder, dates, limit, batches
# --------------------------------------------------------------------------- #


def test_folder_selects_a_role_or_a_display_name(env: Env) -> None:
    inbox = put(env, apple_split(), old_rows=[])
    junk = put(env, forwarded(), role=SpecialFolder.JUNK, old_rows=[forwarded_row()])
    custom = put(env, gmail_inline(), folder_name="Receipts", old_rows=[terms_row()])
    marks = {mid: read(env, mid).change_number for mid in (inbox, junk, custom)}

    assert reparse("--apply", "--folder", "junk", "--folder", "receipts") == 0

    assert read(env, inbox).change_number == marks[inbox]  # not asked for
    assert read(env, junk).change_number > marks[junk]
    assert read(env, custom).change_number > marks[custom]


def test_since_and_before_bound_the_received_date(env: Env) -> None:
    from datetime import UTC, datetime

    early = put(env, apple_split(), old_rows=[])
    late = put(env, gmail_inline(), old_rows=[terms_row()])
    with session_scope(env.factory) as session:
        for mid, when in (
            (early, datetime(2026, 7, 1, tzinfo=UTC)),
            (late, datetime(2026, 10, 20, tzinfo=UTC)),
        ):
            item = session.scalar(select(Item).where(Item.mid == mid))
            assert item is not None
            item.date_received = when
    marks = {mid: read(env, mid).change_number for mid in (early, late)}

    assert reparse("--apply", "--before", "2026-10-14") == 0
    assert read(env, early).change_number > marks[early]
    assert read(env, late).change_number == marks[late]

    assert reparse("--apply", "--since", "2026-10-14T00:00") == 0
    assert read(env, late).change_number > marks[late]


def test_limit_caps_the_changes_of_a_run_and_the_next_run_continues(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    mids = [put(env, apple_split(), old_rows=[]) for _ in range(5)]

    assert reparse("--apply", "--limit", "2", "--batch-size", "1") == 0

    out = capsys.readouterr().out
    assert sum(1 for m in mids if read(env, m).names) == 2
    assert "stopped at the limit of 2 changed message(s)" in out

    assert reparse("--apply", "--limit", "2") == 0
    assert sum(1 for m in mids if read(env, m).names) == 4
    assert reparse("--apply", "--limit", "0") == 0
    assert all(read(env, m).names == ["report.pdf"] for m in mids)


def test_a_dry_run_honours_the_limit_too(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    for _ in range(3):
        put(env, apple_split(), old_rows=[])

    assert reparse("--limit", "1") == 0

    out = capsys.readouterr().out
    assert "1 would be changed" in out and "stopped at the limit" in out


def test_a_batch_is_cut_by_bytes_as_well(env: Env) -> None:
    from pyexchangeserver.admin.reparse import Candidate, Options, _batches

    options = Options(batch_size=100, batch_bytes=10)
    candidates = [Candidate(i, i, size) for i, size in enumerate([4, 4, 4, 30, 1])]
    assert [[c.item_id for c in b] for b in _batches(candidates, options)] == [
        [0, 1],
        [2],
        [3],
        [4],
    ]


def test_an_item_that_changed_since_it_was_read_is_not_overwritten(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Between the read and the write another request (the server is live) edits the item: the
    plan was made on the old state, so it is dropped and reported instead of overwriting."""
    import pyexchangeserver.admin.reparse as module

    mid = put(env, apple_split(), old_rows=[])
    original = module._write_batch

    def edit_then_write(factory, plans, totals, report):  # type: ignore[no-untyped-def]
        with session_scope(factory) as session:
            item = session.scalar(select(Item).where(Item.mid == mid))
            assert item is not None
            item.change_number += 1000
        original(factory, plans, totals, report)

    monkeypatch.setattr(module, "_write_batch", edit_then_write)

    assert reparse("--apply") == 0

    assert read(env, mid).names == []
    assert "changed since it was read" in capsys.readouterr().out
    monkeypatch.setattr(module, "_write_batch", original)
    assert reparse("--apply") == 0
    assert read(env, mid).names == ["report.pdf"]


def test_one_unwritable_message_does_not_stop_the_rest(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import pyexchangeserver.admin.reparse as module

    first = put(env, apple_split(), old_rows=[])
    second = put(env, gmail_inline(), old_rows=[terms_row()])
    real = module.apply_plan

    def flaky(session, item, plan):  # type: ignore[no-untyped-def]
        if item.mid == first:
            item.attachments.append(Attachment(attach_number=0, name="half-written"))
            raise RuntimeError("boom")
        return real(session, item, plan)

    monkeypatch.setattr(module, "apply_plan", flaky)

    assert reparse("--apply") == 1  # a message could not be written: the exit code says so

    assert read(env, first).names == []  # rolled back whole: no half-written row
    assert read(env, second).names != []
    assert "NOT written (RuntimeError: boom)" in capsys.readouterr().out


def test_a_message_that_cannot_be_planned_is_reported_and_the_run_goes_on(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import pyexchangeserver.admin.reparse as module

    bad = put(env, apple_split(), old_rows=[])
    good = put(env, gmail_inline(), old_rows=[terms_row()])
    real = module.plan_message

    def plan(snap, **kwargs):  # type: ignore[no-untyped-def]
        if snap.mid == bad:
            raise ValueError("unplannable")
        return real(snap, **kwargs)

    monkeypatch.setattr(module, "plan_message", plan)

    assert reparse("--apply") == 1

    assert read(env, bad).names == [] and read(env, good).names != []
    assert f"mid {bad}: NOT read (ValueError: unplannable)" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# TNEF (winmail.dat)
# --------------------------------------------------------------------------- #


def winmail_mail(*, with_nested_pdf: bool = False) -> bytes:
    """An Outlook message: a note and a winmail.dat holding two files (and, optionally, a PDF in a
    nested mixed part the old parser never opened)."""
    stream = tb.tnef(
        tb.file_attachment("board-minutes.pdf", b"%PDF-1.7 minutes"),
        tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
    )
    parts = [
        text("plain", "Plain words from Olivia."),
        binary("application/ms-tnef", stream, name="winmail.dat", disposition="attachment"),
    ]
    if with_nested_pdf:
        parts.append(
            multipart(
                "mixed",
                text("plain", "inner note"),
                binary("application/pdf", _PDF, name="nested.pdf", disposition="attachment"),
            )
        )
    return message(multipart("mixed", *parts))


def test_tnef_extracted_rows_and_their_record_are_never_touched(env: Env) -> None:
    """Delivered by today's code (the G2 era): the files are rows and the record names them."""
    mid = put(env, winmail_mail(), old_rows=None)
    before = read(env, mid)
    assert TNEF_MARKER in before.properties
    assert before.names == ["board-minutes.pdf", "figures.csv"]

    assert reparse("--apply", "--prune-stale") == 0

    assert read(env, mid) == before


def test_a_missing_nested_attachment_is_added_beside_tnef_rows_without_moving_them(
    env: Env,
) -> None:
    mid = put(env, winmail_mail(with_nested_pdf=True), old_rows=None)
    full = read(env, mid)
    nested = next(r for r in full.rows if r[2] == "nested.pdf")
    with session_scope(env.factory) as session:  # the state before the parser saw the nested part
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        item.attachments.remove(next(a for a in item.attachments if a.name == "nested.pdf"))
    before = read(env, mid)
    assert "nested.pdf" not in before.names
    with session_scope(env.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        served_before = served_mime(item)

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert [r for r in after.rows if r[2] != "nested.pdf"] == before.rows  # TNEF rows: same ids
    assert next(r for r in after.rows if r[2] == "nested.pdf")[1] > max(r[1] for r in before.rows)
    assert nested[2] == "nested.pdf"
    with session_scope(env.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        assert served_mime(item) == served_before  # the record still expands the same files


def test_mail_delivered_before_tnef_support_gets_its_files_and_the_record(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before the fix the winmail.dat stayed one opaque row and there was no record."""
    raw = winmail_mail()
    from pyexchangeserver.content.mime import parse_message

    tnef_bytes = parse_message(raw).attachments[0].content
    mid = put(
        env,
        raw,
        old_rows=[OldRow("winmail.dat", "application/ms-tnef", tnef_bytes)],
        drop_marker=True,
    )
    assert TNEF_MARKER not in read(env, mid).properties

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.names == ["winmail.dat", "board-minutes.pdf", "figures.csv"]  # the original stays
    assert TNEF_MARKER in after.properties
    assert "winmail.dat: expansion record added" in capsys.readouterr().out
    marker = json.loads(
        next(
            p.value_text
            for p in _item_properties(env, mid)
            if p.prop_key == TNEF_MARKER and p.value_text
        )
    )
    assert marker["parts"][0]["rows"] == [1, 2]  # the ordinals the files really have

    assert reparse("--apply", "--prune-stale") == 0  # the opaque original is the old parser's row

    assert read(env, mid).names == ["board-minutes.pdf", "figures.csv"]


@dataclass
class _Prop:
    prop_key: str
    value_text: str | None


def _item_properties(env: Env, mid: int) -> list[_Prop]:
    with session_scope(env.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        return [_Prop(p.prop_key, p.value_text) for p in item.properties]


def test_a_message_that_is_one_winmail_dat_is_unwrapped_like_delivery_does(env: Env) -> None:
    stream = tb.tnef(tb.file_attachment("contract.pdf", b"%PDF-1.7 contract"))
    raw = message(
        binary("application/ms-tnef", stream, name="winmail.dat", disposition="attachment")
    )
    mid = put(env, raw, old_rows=[], drop_marker=True)  # before R6 G: no rows, no record

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.names == ["contract.pdf"]
    assert TNEF_MARKER in after.properties
    changed = after.change_number
    assert reparse("--apply") == 0
    assert read(env, mid).change_number == changed


def test_a_winmail_dat_that_holds_only_the_body_gives_the_body_back(env: Env) -> None:
    """The message text lives only inside the TNEF: before TNEF support the item had an empty body
    and the opaque winmail.dat row; today's delivery adopts the body and has no row."""
    stream = tb.tnef(message_props=[tb.prop_unicode(tb.PR_BODY, "Words from inside the TNEF")])
    raw = message(
        multipart(
            "mixed",
            text("plain", ""),
            binary("application/ms-tnef", stream, name="winmail.dat", disposition="attachment"),
        )
    )
    mid = put(
        env,
        raw,
        old_rows=[OldRow("winmail.dat", "application/ms-tnef", stream)],
        drop_marker=True,
        body="",
        native_body_type=1,
        body_preview="",
    )

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.body.strip() == "Words from inside the TNEF"
    assert after.preview == "Words from inside the TNEF"
    assert TNEF_MARKER in after.properties
    assert after.names == ["winmail.dat"]  # the old parser's row stays unless --prune-stale
    assert reparse("--apply", "--prune-stale") == 0
    assert read(env, mid).names == []


def test_what_a_client_set_survives_the_reread(env: Env) -> None:
    from pyexchangeserver.store.service import set_categories

    mid = put(env, apple_split(), old_rows=[], is_read=True)
    with session_scope(env.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        set_categories(session, item, ["Red category", "Receipts"])
    before = read(env, mid)
    assert before.properties  # the categories

    assert reparse("--apply") == 0

    after = read(env, mid)
    assert after.is_read is True
    assert after.properties == before.properties
    with session_scope(env.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        stored = {p.prop_key: p.value_text for p in item.properties}
    assert json.loads(next(iter(stored.values())) or "[]") == ["Red category", "Receipts"]


# --------------------------------------------------------------------------- #
# What clients see (live servers on the same database)
# --------------------------------------------------------------------------- #


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


class Live(NamedTuple):
    env: Env
    ews: TestClient
    eas: TestClient


@pytest_asyncio.fixture
async def live(env: Env) -> AsyncIterator[Live]:
    ews = TestClient(TestServer(build_ews_app(env.factory)))
    eas = TestClient(TestServer(build_eas_app(env.factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield Live(env, ews, eas)
    finally:
        await ews.close()
        await eas.close()


def _inbox_fid(env: Env) -> str:
    with session_scope(env.factory) as session:
        fid = session.scalar(
            select(Folder.fid)
            .join(Mailbox, Folder.mailbox_id == Mailbox.id)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == ALICE, Folder.special_role == SpecialFolder.INBOX.value)
        )
        assert fid is not None
        return str(fid)


def _text(element: EasElement, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _commands(collection: EasElement | None) -> list[tuple[str, str, EasElement]]:
    """(Add / Change / Delete, ServerId, command) of a Sync response Collection."""
    if collection is None:
        return []
    commands = collection.find("Commands")
    if commands is None:
        return []
    return [(c.tag, _text(c, "ServerId"), c) for c in commands.children]


def _file_references(change: EasElement) -> list[str]:
    app = change.find("ApplicationData")
    assert app is not None
    attachments = app.find("Attachments")
    if attachments is None:
        return []
    return [_text(a, "FileReference") for a in attachments.children if a.tag == "Attachment"]


async def test_eas_sees_one_change_with_the_new_attachments_and_the_old_reference_still_works(
    live: Live,
) -> None:
    env = live.env
    kept = put(env, gmail_inline(), old_rows=[terms_row()])
    other = put(env, plain_mail(), old_rows=None)  # a bystander that must not change
    client = EasClient(live.eas, username=ALICE, password="pw")
    fid = _inbox_fid(env)
    primed = await client.sync(fid, "0")
    first = await client.sync(fid, _text(primed, "SyncKey"))
    adds = {sid: cmd for tag, sid, cmd in _commands(first) if tag == "Add"}
    assert set(adds) == {str(kept), str(other)}
    assert _file_references(adds[str(kept)]) == [f"{kept}:0"]  # what the phone holds today
    key = _text(first, "SyncKey")

    assert await asyncio.to_thread(reparse, "--apply") == 0

    after = await client.sync(fid, key)
    changes = _commands(after)
    assert [(tag, sid) for tag, sid, _ in changes] == [("Change", str(kept))]
    references = _file_references(changes[0][2])
    assert references == [f"{kept}:0", f"{kept}:1"]  # the held FileReference is still there
    fetched = await client.fetch_attachment(f"{kept}:0")  # ... and still fetches the PDF
    assert _text(fetched, "Status") == "1"
    new = await client.fetch_attachment(f"{kept}:1")  # the inline image that was missed
    assert _text(new, "Status") == "1"
    # once delivered, the next Sync has nothing, and neither does a second apply
    key = _text(after, "SyncKey")
    assert await asyncio.to_thread(reparse, "--apply") == 0
    quiet = await client.sync_poll(fid, key)
    assert quiet is None or _commands(quiet) == []


async def test_ews_sees_one_update_with_the_new_attachments(live: Live) -> None:
    env = live.env
    mid = put(env, apple_split(), old_rows=[])
    other = put(env, plain_mail(), old_rows=None)
    client = EwsClient(live.ews, username=ALICE, password="pw")
    (first,) = await client.sync_folder_items("inbox")
    assert len(first.findall(f"{_m('Changes')}/{_t('Create')}")) == 2
    state = first.findtext(_m("SyncState")) or ""
    with session_scope(env.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        old_change = item.change_number

    assert await asyncio.to_thread(reparse, "--apply") == 0

    (delta,) = await client.sync_folder_items("inbox", state)
    updates = delta.findall(f"{_m('Changes')}/{_t('Update')}")
    assert len(updates) == 1 and not delta.findall(f"{_m('Changes')}/{_t('Create')}")
    (message_el,) = list(updates[0])
    assert message_el.findtext(_t("HasAttachments")) == "true"
    names = [
        a.findtext(_t("Name"))
        for a in message_el.findall(f"{_t('Attachments')}/{_t('FileAttachment')}")
    ]
    assert names == ["report.pdf"]
    assert read(env, other).rows == []
    assert read(env, mid).change_number > old_change
    state = delta.findtext(_m("SyncState")) or ""
    assert await asyncio.to_thread(reparse, "--apply") == 0
    (quiet,) = await client.sync_folder_items("inbox", state)
    assert not quiet.findall(f"{_m('Changes')}/*")


async def test_clients_see_a_message_lose_its_phantom_attachment(live: Live) -> None:
    """mixed(note) with only the old parser's 0-byte container row: after --prune-stale the EAS
    Change carries no Attachments (the message has none) and EWS says HasAttachments false."""
    env = live.env
    raw = message(multipart("mixed", multipart("mixed", text("plain", "just words"))))
    mid = put(env, raw, old_rows=[OldRow("attachment", "multipart/mixed", b"")])
    eas = EasClient(live.eas, username=ALICE, password="pw")
    ews = EwsClient(live.ews, username=ALICE, password="pw")
    fid = _inbox_fid(env)
    primed = await eas.sync(fid, "0")
    first = await eas.sync(fid, _text(primed, "SyncKey"))
    ((_, _, add),) = _commands(first)
    assert _file_references(add) == [f"{mid}:0"]
    (first_ews,) = await ews.sync_folder_items("inbox")
    state = first_ews.findtext(_m("SyncState")) or ""

    assert await asyncio.to_thread(reparse, "--apply", "--prune-stale") == 0

    after = await eas.sync(fid, _text(first, "SyncKey"))
    ((tag, sid, change),) = _commands(after)
    assert (tag, sid) == ("Change", str(mid))
    assert _file_references(change) == []
    (delta,) = await ews.sync_folder_items("inbox", state)
    (update,) = delta.findall(f"{_m('Changes')}/{_t('Update')}")
    assert update[0].findtext(_t("HasAttachments")) == "false"
