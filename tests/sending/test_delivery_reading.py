"""``deliver()`` in two halves, one reading for every copy of the bytes.

``prepare_delivery(raw)`` reads the message once (no session) and ``store_delivery(session, mailbox,
reading, ...)`` files it. ``deliver`` used to parse the whole message seven times for a plain note
to a mailbox with OOF on, and again for every delegate's copy of a meeting message; all of it inside
the caller's write transaction. These tests pin:

* how many whole-message parses a delivery makes (the lock probe,
``tests/support/write_lock_probe.py``);
* that one reading stored into several mailboxes and folders makes the rows a ``deliver()`` of the
  same bytes would, and is itself left exactly as it was;
* that the received-note variant (winmail.dat unwrapped) and its expansion record are what the old
  in-place computation gave, and that a Sent copy of the same reading is not unwrapped;
* that ``admin.reparse.delivery_reading`` runs the very code delivery runs, on a corpus;
* that the iMIP extractors, ``scheduling_method`` and OOF's loop guards answer as they did.
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import random
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import imip_shapes
import mime_fixtures as mf
import tnef_builder as tb
from pyexchangeserver.admin.reparse import delivery_reading
from pyexchangeserver.compose import TNEF_MARKER, mark_tnef_expansion, served_mime, served_size
from pyexchangeserver.content.headerguard import COMPAT32_POLICY, DEFAULT_POLICY, parse_bytes
from pyexchangeserver.content.imip import (
    MeetingReply,
    Party,
    _calendar_texts,
    _method_of,
    _responding_attendee,
    _walk_calendar_parts,
    build_meeting_email,
    build_vcalendar,
    dtstamp_of,
    extract_meeting_cancellation,
    extract_meeting_counter,
    extract_meeting_reply,
    extract_meeting_request,
    parse_vcalendar,
    read_calendar,
    scheduling_method,
    sequence_of,
)
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.content.tnef import unwrap_note_tnef
from pyexchangeserver.delivery import (
    DELEGATE_COPY_KEY,
    deliver,
    file_sent_copy,
    prepare_delivery,
    store_delivery,
)
from pyexchangeserver.oof import _suppresses_auto_reply
from pyexchangeserver.store import (
    Attachment,
    Item,
    Mailbox,
    OofSettings,
    OofState,
    OutboundMessage,
    SpecialFolder,
    create_user,
    session_scope,
    set_delegate,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import LockProbe, lock_probe

OWNER = "alice@example.com"
PEER = "bob@example.com"
REFERENCE_OWNER = "carol@example.com"
REFERENCE_PEER = "dave@example.com"
DELEGATE = "asst@example.com"
DELEGATE_TWO = "erin@example.com"
EXTERNAL = "olivia@remote.example"
ORGANIZER = "organizer@remote.example"
RECEIVED = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
TNEF_LOGGER = "pyexchangeserver.delivery"
PDF = b"%PDF-1.4 pretend " + bytes(range(256))


# --------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------- #


def _users(session: Session, *addresses: str) -> None:
    for address in addresses:
        create_user(session, address, "pw", display_name=address.split("@")[0].title())


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _oof_on(session: Session, address: str = OWNER) -> None:
    user = user_by_address(session, address)
    assert user is not None
    session.add(
        OofSettings(
            user_id=user.id,
            state=OofState.ENABLED,
            internal_reply="Away (internal).",
            external_reply="Away (external).",
            internal_enabled=True,
            internal_body_type="TEXT",
            external_body_type="TEXT",
            external_audience="all",
            activation_id=1,
        )
    )
    session.flush()


def _grant_copies(session: Session, owner: str, *delegates: str) -> None:
    """``delegates`` receive copies of ``owner``'s meeting messages; the owner keeps hers."""
    mailbox = _mailbox(session, owner)
    for address in delegates:
        grantee = user_by_address(session, address)
        assert grantee is not None
        set_delegate(session, mailbox, grantee, receive_copies_of_meeting_messages=True)
    mailbox.deliver_meeting_requests = "DelegatesAndMe"
    session.flush()


def _inbox(session: Session, address: str) -> list[Item]:
    mailbox = _mailbox(session, address)
    folder = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    assert folder is not None
    return list(session.scalars(select(Item).where(Item.folder_id == folder.id)))


def _big_note(*, to: str = OWNER, headers: dict[str, str] | None = None) -> bytes:
    """About 1 MiB of mail from outside: a few words and one attachment of random bytes."""
    message = EmailMessage()
    message["From"] = f"Olivia <{EXTERNAL}>"
    message["To"] = to
    message["Subject"] = "Quarterly figures"
    message["Message-ID"] = "<figures-1@remote.example>"
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content("The figures are attached.\n")
    message.add_attachment(
        random.Random(7).randbytes(780_000),
        maintype="application",
        subtype="octet-stream",
        filename="figures.bin",
    )
    raw = message.as_bytes()
    assert len(raw) >= 1_000_000
    return raw


def _big_request(*, to: str = OWNER, uid: str = "big-meeting-1") -> bytes:
    """About 1 MiB meeting REQUEST from its organizer (the notes are the megabyte)."""
    organizer = Party(email=ORGANIZER, name="Carol Organizer")
    guests = [Party(email=to, partstat="NEEDS-ACTION")]
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260801T090000Z",
        dtstart="20260801T150000Z",
        dtend="20260801T160000Z",
        summary="Planning",
        organizer=organizer,
        attendees=guests,
        method="REQUEST",
    )
    raw = build_meeting_email(
        organizer=organizer,
        attendees=guests,
        subject="Planning",
        vcalendar=vcalendar,
        method="REQUEST",
        body="Notes for the planning meeting, a line of them.\n" * 22_000,
    )
    assert len(raw) >= 1_000_000
    return raw


def _assert_whole_parses_at_most(probe: LockProbe, limit: int) -> None:
    """The delivery read the whole message no more than ``limit`` times (header blocks are free)."""
    parses = probe.whole_parses()
    assert len(parses) <= limit, (
        f"{len(parses)} whole-message parses of at least {probe.threshold:,} bytes, "
        f"at most {limit} allowed:\n" + "\n".join(f"  - {op.describe()}" for op in parses)
    )


def _rows(item: Item, *, clock: bool = True) -> dict[str, Any]:
    """What a delivery wrote for ``item``: its columns and child rows, but not its ids or change
    numbers (they belong to the mailbox). ``clock=False`` leaves out what is read from the clock
    when the caller did not pin ``received_at``."""
    names = [
        "message_class",
        "subject",
        "is_read",
        "is_associated",
        "size",
        "date_sent",
        "internet_message_id",
        "conversation_id",
        "native_body_type",
        "body",
        "body_preview",
        "internet_cpid",
        "mime_blob",
    ]
    if clock:
        names += ["date_received", "conversation_index"]
    return {
        **{name: getattr(item, name) for name in names},
        "recipients": [
            (
                int(r.recipient_type),
                r.email_address,
                r.display_name,
                r.routing_type,
                r.attendee_status,
                r.attendee_type,
            )
            for r in item.recipients
        ],
        "attachments": [
            (a.attach_number, a.name, a.content_type, a.content_id, a.is_inline, a.size, a.content)
            for a in sorted(item.attachments, key=lambda a: a.attach_number)
        ],
        "properties": [
            (p.prop_key, p.prop_type, p.value_text, p.value_blob)
            for p in sorted(item.properties, key=lambda p: p.prop_key)
        ],
    }


def _outlook_tnef_mail(stream: bytes, *, text: str = "", subject: str = "Q3 numbers") -> bytes:
    """What Outlook sends: a note and its winmail.dat."""
    message = EmailMessage()
    message["Received"] = "from relay.example by mx.example; Tue, 21 Jul 2026 09:30:00 +0000"
    message["From"] = f"Olivia Outlook <{EXTERNAL}>"
    message["To"] = OWNER
    message["Subject"] = subject
    message["Message-ID"] = "<q3@remote.example>"
    message.set_content(text)
    message.add_attachment(
        stream, maintype="application", subtype="ms-tnef", filename="winmail.dat"
    )
    return message.as_bytes()


def _html_adopting_stream() -> bytes:
    """A TNEF with two files and a body: the note's own text is empty, so the body is adopted."""
    return tb.tnef(
        tb.file_attachment("Quarterly report.pdf", PDF),
        tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
        message_props=[
            tb.prop_binary(tb.PR_BODY_HTML, b"<p>Hello <b>rich</b> world</p>"),
            tb.prop_unicode(tb.PR_BODY, "Hello rich world"),
        ],
    )


def _legacy_marker(raw: bytes) -> str | None:
    """The TNEF_MARKER JSON the old code left on a received note of ``raw``: the in-place
    ``unwrap_note_tnef`` reading, a throw-away item made the way delivery makes the real one, and
    ``mark_tnef_expansion`` as it has always been called."""
    parsed = parse_message(raw)
    outcome = unwrap_note_tnef(parsed, raw)
    trial = Item(mime_blob=raw, native_body_type=parsed.native_body_type, body=parsed.native_body)
    trial.attachments = [
        Attachment(attach_number=i, name=a.name, content_type=a.content_type, content=a.content)
        for i, a in enumerate(parsed.attachments)
    ]
    if not mark_tnef_expansion(trial, outcome, parsed.attachments):
        return None
    return next(p.value_text for p in trial.properties if p.prop_key == TNEF_MARKER)


def _marker(item: Item) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == TNEF_MARKER), None)


# --------------------------------------------------------------------------- #
# The parse counts
# --------------------------------------------------------------------------- #


def test_a_plain_delivery_with_oof_on_reads_the_message_at_most_twice(
    factory: sessionmaker[Session],
) -> None:
    """Before the change, parse_message, the four iMIP extractors, OOF's loop guards and its
    scheduling method each read the whole message (7). Now: parse_message and one walk of the
    calendar parts."""
    raw = _big_note()
    with session_scope(factory) as session:
        _users(session, OWNER)
        _oof_on(session)

    with lock_probe() as probe, session_scope(factory) as session:
        deliver(session, _mailbox(session, OWNER), raw)

    _assert_whole_parses_at_most(probe, 2)
    with session_scope(factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()  # OOF ran every check
        assert json.loads(queued.envelope_to) == [EXTERNAL]
        assert len(_inbox(session, OWNER)) == 1


@pytest.mark.parametrize("oof", [False, True], ids=["oof-off", "oof-on"])
def test_a_meeting_request_and_its_delegates_copy_read_the_message_at_most_twice(
    factory: sessionmaker[Session], oof: bool
) -> None:
    """Before the change, parse_message and two extractors read the message for the owner's copy and
    again for the delegate's (6, and 8 with OOF on). Now: one reading is stored for both."""
    raw = _big_request()
    with session_scope(factory) as session:
        _users(session, OWNER, DELEGATE)
        _grant_copies(session, OWNER, DELEGATE)
        if oof:
            _oof_on(session)

    with lock_probe() as probe, session_scope(factory) as session:
        deliver(session, _mailbox(session, OWNER), raw)

    _assert_whole_parses_at_most(probe, 2)
    with session_scope(factory) as session:
        (mine,) = _inbox(session, OWNER)
        (theirs,) = _inbox(session, DELEGATE)
        assert mine.message_class == theirs.message_class == "IPM.Schedule.Meeting.Request"
        assert {p.prop_key for p in theirs.properties} >= {DELEGATE_COPY_KEY}
        assert DELEGATE_COPY_KEY not in {p.prop_key for p in mine.properties}
        assert session.scalars(select(OutboundMessage)).all() == []  # a meeting is never answered


# --------------------------------------------------------------------------- #
# One reading, several copies
# --------------------------------------------------------------------------- #


def _reading_cases() -> dict[str, bytes]:
    """Messages of the shapes whose copies differ most by folder: a winmail.dat that supplies the
    body, a meeting request, a note with a large attachment, and a plain note."""
    return {
        "a note with a winmail.dat that supplies the body": _outlook_tnef_mail(
            _html_adopting_stream()
        ),
        "a meeting request": imip_shapes.outlook_mail(OWNER, uid="outlook-1"),
        "a note with an attachment": _big_note(),
        "a plain note": mf.message(mf.text("plain", "Hello Alice")),
    }


READING_CASES = _reading_cases()


@pytest.mark.parametrize("name", list(READING_CASES))
def test_one_reading_stored_twice_makes_the_rows_two_deliveries_make(
    factory: sessionmaker[Session], name: str
) -> None:
    """An Inbox in one mailbox and the Sent folder of another, from ONE ``PreparedDelivery``: each
    copy is what ``deliver()`` of the same bytes makes, and the reading is exactly as it was."""
    raw = READING_CASES[name]
    with session_scope(factory) as session:
        _users(session, OWNER, PEER, REFERENCE_OWNER, REFERENCE_PEER)
        _oof_on(session)  # the hooks read the reading too
        prepared = prepare_delivery(raw)
        before = copy.deepcopy(prepared)

        inbox_copy = store_delivery(
            session, _mailbox(session, OWNER), prepared, received_at=RECEIVED
        )
        sent_copy = store_delivery(
            session,
            _mailbox(session, PEER),
            prepared,
            folder_role=SpecialFolder.SENT,
            received_at=RECEIVED,
        )
        assert prepared == before

        reference_inbox = deliver(
            session, _mailbox(session, REFERENCE_OWNER), raw, received_at=RECEIVED
        )
        reference_sent = deliver(
            session,
            _mailbox(session, REFERENCE_PEER),
            raw,
            folder_role=SpecialFolder.SENT,
            received_at=RECEIVED,
        )
        assert _rows(inbox_copy) == _rows(reference_inbox)
        assert _rows(sent_copy) == _rows(reference_sent)
        # ... and not one row object is shared between the two copies
        for table in ("recipients", "attachments", "properties"):
            ours = {id(row) for row in getattr(inbox_copy, table)}
            theirs = {id(row) for row in getattr(sent_copy, table)}
            assert not ours & theirs
        assert inbox_copy.is_read is False and sent_copy.is_read is True


def test_a_request_with_no_uid_gets_its_own_uid_in_each_copy(
    factory: sessionmaker[Session],
) -> None:
    """The synthetic UID is minted per copy, as two ``deliver()`` calls would mint it."""
    organizer = Party(email=ORGANIZER, name="Carol Organizer")
    guests = [Party(email=OWNER), Party(email=PEER)]
    vcalendar = build_vcalendar(
        uid="",
        dtstamp="20260801T090000Z",
        dtstart="20260801T150000Z",
        dtend="20260801T160000Z",
        summary="Planning",
        organizer=organizer,
        attendees=guests,
        method="REQUEST",
    )
    raw = build_meeting_email(
        organizer=organizer, attendees=guests, subject="Planning", vcalendar=vcalendar
    )
    with session_scope(factory) as session:
        _users(session, OWNER, PEER)
        prepared = prepare_delivery(raw)
        first = store_delivery(session, _mailbox(session, OWNER), prepared)
        second = store_delivery(session, _mailbox(session, PEER), prepared)

        def uid(item: Item) -> str:
            (value,) = [p.value_text for p in item.properties if p.prop_key == "eas:Calendar:UID"]
            assert value
            return value

        assert uid(first) != uid(second)
        assert first.message_class == second.message_class == "IPM.Schedule.Meeting.Request"
        assert prepared.request is not None and not prepared.request.get("uid")


def test_the_fan_out_stores_one_reading_for_every_delegate(
    factory: sessionmaker[Session],
) -> None:
    """Each delegate's copy is the copy a ``deliver(raw, hooks=False)`` into their mailbox makes,
    and the reading the owner's delivery was given comes out unchanged."""
    raw = imip_shapes.outlook_mail(OWNER, uid="outlook-1")
    with session_scope(factory) as session:
        _users(session, OWNER, DELEGATE, DELEGATE_TWO, REFERENCE_OWNER)
        _grant_copies(session, OWNER, DELEGATE, DELEGATE_TWO)
        prepared = prepare_delivery(raw)
        before = copy.deepcopy(prepared)

        store_delivery(session, _mailbox(session, OWNER), prepared)

        assert prepared == before
        reference = deliver(session, _mailbox(session, REFERENCE_OWNER), raw, hooks=False)
        for address in (DELEGATE, DELEGATE_TWO):
            (copy_,) = _inbox(session, address)
            expected = _rows(reference, clock=False)
            expected["properties"] = sorted(
                [*expected["properties"], (DELEGATE_COPY_KEY, 0x1F, "1", None)],
                key=lambda row: row[0],
            )
            assert _rows(copy_, clock=False) == expected


def test_file_sent_copy_stores_the_reading_it_is_given(factory: sessionmaker[Session]) -> None:
    """The Sent copy of a message the caller has read already: the same rows as without the
    reading, Bcc rows included; and a reading of other bytes is refused, not stored."""
    raw = _big_note(to=PEER)
    blind = [("zed@remote.example", "Zed")]
    with session_scope(factory) as session:
        _users(session, OWNER, REFERENCE_OWNER)
        read = file_sent_copy(
            session,
            _mailbox(session, OWNER),
            raw,
            blind=blind,
            prepared=prepare_delivery(raw),
        )
        plain = file_sent_copy(session, _mailbox(session, REFERENCE_OWNER), raw, blind=blind)
        assert _rows(read, clock=False) == _rows(plain, clock=False)
        assert read.is_read is True and read.folder.special_role == SpecialFolder.SENT.value
        with pytest.raises(ValueError, match="reading"):
            file_sent_copy(
                session,
                _mailbox(session, OWNER),
                raw,
                prepared=prepare_delivery(raw + b"\r\nother bytes"),
            )


# --------------------------------------------------------------------------- #
# winmail.dat: the received-note variant and its expansion record
# --------------------------------------------------------------------------- #


def test_a_winmail_dat_reading_unwraps_in_an_inbox_and_stays_opaque_in_sent(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    raw = _outlook_tnef_mail(_html_adopting_stream())
    legacy = parse_message(raw)
    legacy_outcome = unwrap_note_tnef(legacy, raw)
    assert legacy_outcome.unwrapped == 1 and legacy_outcome.body_adopted
    expected_marker = _legacy_marker(raw)
    assert expected_marker is not None

    with session_scope(factory) as session:
        _users(session, OWNER, PEER)
        prepared = prepare_delivery(raw)
        before = copy.deepcopy(prepared)
        with caplog.at_level(logging.INFO, logger=TNEF_LOGGER):
            inbox_copy = store_delivery(session, _mailbox(session, OWNER), prepared)
            info = [r.getMessage() for r in caplog.records if r.levelname == "INFO"]
            caplog.clear()
            sent_copy = store_delivery(
                session, _mailbox(session, PEER), prepared, folder_role=SpecialFolder.SENT
            )
            warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]

        # received: the files inside are the rows, the body is the TNEF's, the record is the old one
        assert [
            (a.attach_number, a.name, a.content_type, a.content)
            for a in sorted(inbox_copy.attachments, key=lambda a: a.attach_number)
        ] == [(i, a.name, a.content_type, a.content) for i, a in enumerate(legacy.attachments)]
        assert [a.name for a in inbox_copy.attachments] == ["Quarterly report.pdf", "figures.csv"]
        assert (inbox_copy.native_body_type, inbox_copy.body, inbox_copy.body_preview) == (
            legacy.native_body_type,
            legacy.native_body,
            legacy.body_preview,
        )
        assert inbox_copy.native_body_type == 2
        assert _marker(inbox_copy) == expected_marker
        assert inbox_copy.mime_blob == raw
        assert served_size(inbox_copy) == json.loads(expected_marker)["size"]
        served = served_mime(inbox_copy)
        assert served is not None and b"winmail.dat" not in served
        assert info == ["TNEF (winmail.dat) unwrapped: 1 part(s), 2 attachment(s) extracted"]

        # authored: the same reading, as it was parsed: winmail.dat opaque, no record, a warning
        plain = parse_message(raw)
        assert (
            [a.name for a in sent_copy.attachments]
            == ["winmail.dat"]
            == [a.name for a in plain.attachments]
        )
        assert (sent_copy.native_body_type, sent_copy.body) == (
            plain.native_body_type,
            plain.native_body,
        )
        assert _marker(sent_copy) is None
        (warning,) = warnings
        assert warning.startswith("TNEF (winmail.dat) attachment stored unparsed from olivia@")
        assert "not a received note" in warning
        assert prepared == before


def test_a_message_that_is_one_tnef_entity_is_unwrapped_in_an_inbox_only(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    """No multipart around the winmail.dat: the message parser lists no attachment for it, the
    received-note reading stands it in and the record says the part is the whole message; an
    authored copy of the same reading has no attachment row and logs nothing, as it always had."""
    raw = _whole_tnef(
        tb.tnef(tb.file_attachment("report.pdf", PDF), tb.file_attachment("figures.csv", b"a,b\n"))
    )
    expected_marker = _legacy_marker(raw)
    assert expected_marker is not None and json.loads(expected_marker)["parts"][0]["top"] is True
    caplog.clear()

    with session_scope(factory) as session:
        _users(session, OWNER, PEER)
        prepared = prepare_delivery(raw)
        before = copy.deepcopy(prepared)
        with caplog.at_level(logging.INFO, logger=TNEF_LOGGER):
            inbox_copy = store_delivery(session, _mailbox(session, OWNER), prepared)
            sent_copy = store_delivery(
                session, _mailbox(session, PEER), prepared, folder_role=SpecialFolder.SENT
            )

        assert [a.name for a in inbox_copy.attachments] == ["report.pdf", "figures.csv"]
        assert _marker(inbox_copy) == expected_marker
        served = served_mime(inbox_copy)
        assert served is not None and served.count(b"Content-Disposition: attachment") == 2
        assert list(sent_copy.attachments) == [] and _marker(sent_copy) is None
        assert [r.levelname for r in caplog.records] == ["INFO"]  # the Inbox copy's unwrapping
        assert prepared == before


def _deeply_nested_tnef_mail(depth: int) -> bytes:
    """A winmail.dat at the bottom of ``depth`` nested multiparts: the message parser reads it
    (it goes 64 deep), the expansion record's splitter does not (24)."""
    stream = tb.tnef(tb.file_attachment("deep.txt", b"far down"))
    part = mf.multipart(
        "mixed",
        mf.text("plain", "words"),
        mf.binary("application/ms-tnef", stream, name="winmail.dat", disposition="attachment"),
    )
    for _ in range(depth - 1):
        part = mf.multipart("mixed", part)
    return mf.message(part)


def test_an_expansion_that_cannot_be_built_is_logged_and_not_recorded(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    """The files are rows anyway and the message is stored, with the warning
    ``mark_tnef_expansion`` has always given: the same text, with the item's mid."""
    raw = _deeply_nested_tnef_mail(30)
    assert _legacy_marker(raw) is None  # the old code cannot record it either
    caplog.clear()  # (and says so)

    with session_scope(factory) as session:
        _users(session, OWNER)
        prepared = prepare_delivery(raw)
        assert prepared.received_note is not None
        assert prepared.received_note.expansion is not None
        assert prepared.received_note.expansion.value is None
        with caplog.at_level(logging.WARNING):
            item = store_delivery(session, _mailbox(session, OWNER), prepared)
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]

        assert [a.name for a in item.attachments] == ["deep.txt"]
        assert _marker(item) is None
        assert warnings == [f"TNEF expansion not recorded for mid={item.mid} (nested too deeply)"]


# --------------------------------------------------------------------------- #
# The corpus: what reparse reads is what delivery reads
# --------------------------------------------------------------------------- #

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)


def _whole_tnef(stream: bytes) -> bytes:
    """A message that is one TNEF entity: no multipart around it."""
    body = base64.encodebytes(stream).decode("ascii").replace("\n", "\r\n")
    return (
        "From: olivia@remote.example\r\nTo: alice@example.com\r\nSubject: Whole\r\n"
        "Message-ID: <whole@remote.example>\r\nMIME-Version: 1.0\r\n"
        'Content-Type: application/ms-tnef; name="winmail.dat"\r\n'
        "Content-Transfer-Encoding: base64\r\n\r\n" + body
    ).encode("ascii")


def _corpus() -> dict[str, bytes]:
    attached_pdf = mf.binary("application/pdf", PDF, name="a.pdf", disposition="attachment")
    inline_png = mf.binary("image/png", _PNG, name="logo.png", disposition="inline", cid="logo")
    forwarded = (
        "Content-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n"
        "From: dan@example.net\r\nTo: bob@example.com\r\nSubject: The original\r\n\r\n"
        "inner text\r\n"
    )
    tnef_two_files = tb.tnef(
        tb.file_attachment("report.pdf", PDF), tb.file_attachment("figures.csv", b"a,b\n1,2\n")
    )
    embedded = tb.raw_attachment(
        tb.prop_long(tb.PR_ATTACH_METHOD, 5), tb.prop_object(tb.PR_ATTACH_DATA, b"nested")
    )
    mixed_with_two_tnef = EmailMessage()
    mixed_with_two_tnef["From"] = EXTERNAL
    mixed_with_two_tnef["To"] = OWNER
    mixed_with_two_tnef["Subject"] = "Two"
    mixed_with_two_tnef.set_content("see attached")
    mixed_with_two_tnef.add_attachment(PDF, maintype="application", subtype="pdf", filename="a.pdf")
    for index, name in enumerate(("a.txt", "b.txt")):
        mixed_with_two_tnef.add_attachment(
            tb.tnef(tb.file_attachment(name, b"file %d" % index)),
            maintype="application",
            subtype="ms-tnef",
            filename="winmail.dat",
        )
    corpus: dict[str, bytes] = {
        # tests/support/mime_fixtures.py
        "plain text": mf.message(mf.text("plain", "Hello Bob")),
        "html only": mf.message(mf.text("html", "<p>Hello <b>Bob</b></p>")),
        "alternative": mf.message(
            mf.multipart("alternative", mf.text("plain", "hi"), mf.text("html", "<b>hi</b>"))
        ),
        "mixed with a pdf": mf.message(
            mf.multipart("mixed", mf.text("plain", "see"), attached_pdf)
        ),
        "related with an inline image": mf.message(
            mf.multipart("related", mf.text("html", '<img src="cid:logo">'), inline_png)
        ),
        "html split around an attachment": mf.message(
            mf.multipart(
                "mixed", mf.text("html", "<p>a</p>"), attached_pdf, mf.text("html", "<p>b</p>")
            )
        ),
        "a calendar alternative": mf.message(
            mf.multipart("alternative", mf.text("plain", "m"), mf.CALENDAR_ALTERNATIVE)
        ),
        "a forwarded message": mf.message(
            mf.multipart("mixed", mf.text("plain", "fwd"), forwarded)
        ),
        # tests/support/imip_shapes.py
        "an Outlook invitation": imip_shapes.outlook_mail(OWNER, uid="outlook-1"),
        "a Google invitation": imip_shapes.google_mail(OWNER, uid="google-1"),
        "an Apple invitation": imip_shapes.apple_mail(OWNER, uid="apple-1"),
        "an Outlook cancellation": imip_shapes.outlook_mail(
            OWNER, uid="outlook-1", method="CANCEL"
        ),
        "an Outlook answer": imip_shapes.outlook_mail(OWNER, uid="outlook-1", method="REPLY"),
        "an Outlook proposal": imip_shapes.outlook_mail(OWNER, uid="outlook-1", method="COUNTER"),
        "an all-day invitation": imip_shapes.date_invitation_mail(
            ["DTSTART;VALUE=DATE:20261020", "DTEND;VALUE=DATE:20261021", "UID:all-day-1"],
            to=OWNER,
        ),
        # tests/support/tnef_builder.py
        "a winmail.dat with files": _outlook_tnef_mail(tnef_two_files, text="Plain words."),
        "a winmail.dat that supplies the body": _outlook_tnef_mail(_html_adopting_stream()),
        "a winmail.dat with an RTF body": _outlook_tnef_mail(
            tb.tnef(
                tb.file_attachment("a.txt", b"A"),
                message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)],
            )
        ),
        "a winmail.dat with an embedded message": _outlook_tnef_mail(
            tb.tnef(tb.file_attachment("a.txt", b"A"), embedded), text="x"
        ),
        "a winmail.dat that cannot be read": _outlook_tnef_mail(b"definitely not tnef", text="x"),
        "a winmail.dat with nothing to take": _outlook_tnef_mail(
            tb.tnef(message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)]),
            text="x",
        ),
        "two winmail.dat beside a pdf": mixed_with_two_tnef.as_bytes(),
        # a message that is one TNEF entity
        "a message that is one TNEF entity": _whole_tnef(tnef_two_files),
        "a message that is one unreadable TNEF entity": _whole_tnef(b"\x78\x9f\x3e\x22junk"),
        # 8-bit headers
        "8-bit headers (latin-1)": (
            b"From: Jos\xe9 <jose@example.com>\r\nTo: alice@example.com\r\n"
            b"Subject: caf\xe9 meeting\r\nMessage-ID: <latin1@example.com>\r\n"
            b"Content-Type: text/plain; charset=iso-8859-1\r\n"
            b"Content-Transfer-Encoding: 8bit\r\n\r\ncaf\xe9\r\n"
        ),
        "8-bit headers (utf-8)": (
            "From: José <jose@example.com>\r\nTo: alice@example.com\r\n"
            "Subject: café 会议\r\nMessage-ID: <utf8@example.com>\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            "Content-Transfer-Encoding: 8bit\r\n\r\ncafé\r\n"
        ).encode(),
        "an encoded word that decodes to a line break": (
            b"From: Dan <dan@example.net>\r\nTo: alice@example.com\r\n"
            b"Subject: =?utf-8?q?Hi=0D=0ABcc=3A_x?=\r\nMessage-ID: <crlf@example.net>\r\n"
            b"\r\nbody\r\n"
        ),
    }
    return corpus


CORPUS = _corpus()


@pytest.mark.parametrize("name", list(CORPUS))
def test_delivery_reading_is_the_old_in_place_computation(name: str) -> None:
    """``admin.reparse.delivery_reading`` equals ``parse_message`` then ``unwrap_note_tnef``, over
    every field of the message and every flag of the outcome."""
    raw = CORPUS[name]
    legacy = parse_message(raw)
    legacy_outcome = unwrap_note_tnef(legacy, raw)

    parsed, outcome = delivery_reading(raw)

    assert parsed == legacy
    assert outcome == legacy_outcome
    assert (outcome.unwrapped, outcome.extracted, outcome.body_adopted) == (
        legacy_outcome.unwrapped,
        legacy_outcome.extracted,
        legacy_outcome.body_adopted,
    )
    # ... with the same identities between the parts and the attachments (the record is made
    # from them: ``mark_tnef_expansion`` finds a file's row by ``id``)
    assert all(
        any(file is attachment for attachment in parsed.attachments)
        for part in outcome.parts
        for file in part.files
    )


@pytest.mark.parametrize("name", list(CORPUS))
def test_a_prepared_delivery_reads_the_corpus_as_delivery_reading_does(name: str) -> None:
    raw = CORPUS[name]
    prepared = prepare_delivery(raw)
    before = copy.deepcopy(prepared)

    # the shared reading is parse_message's, whatever the TNEF outcome
    assert prepared.parsed == parse_message(raw)
    assert prepared.raw is raw
    # the received-note reading is what reparse reads
    parsed, outcome = delivery_reading(raw)
    note = prepared.received_note
    if outcome.unwrapped or outcome.opaque:
        assert note is not None
        assert (note.parsed, note.outcome) == (parsed, outcome)
        assert (note.expansion is not None) == bool(outcome.unwrapped)
    else:
        assert note is None
        assert prepared.parsed == parsed
    # the meeting answers are the extractors'
    assert prepared.request == extract_meeting_request(raw)
    assert prepared.cancellation == extract_meeting_cancellation(raw)
    assert prepared.counter == extract_meeting_counter(raw)
    assert prepared.reply == extract_meeting_reply(raw)
    assert prepared == before


# --------------------------------------------------------------------------- #
# content/imip.py: one walk, the old answers
# --------------------------------------------------------------------------- #


def _legacy_request(raw: bytes) -> dict[str, str] | None:
    for text, param_method in _calendar_texts(raw):
        data = parse_vcalendar(text)
        if _method_of(data, param_method) == "REQUEST":
            return data
    return None


def _legacy_cancellation(raw: bytes) -> dict[str, str] | None:
    for text, param_method in _calendar_texts(raw):
        data = parse_vcalendar(text)
        if _method_of(data, param_method) == "CANCEL":
            return data
    return None


def _legacy_counter(raw: bytes) -> dict[str, str] | None:
    for text, param_method in _calendar_texts(raw):
        data = parse_vcalendar(text)
        if _method_of(data, param_method) == "COUNTER":
            partstat, attendee = _responding_attendee(text)
            if attendee:
                data["attendee"] = attendee
            if partstat:
                data["partstat"] = partstat
            return data
    return None


def _legacy_reply(raw: bytes) -> MeetingReply | None:
    for text, param_method in _calendar_texts(raw):
        event = parse_vcalendar(text)
        partstat, address = _responding_attendee(text)
        if _method_of(event, param_method) == "REPLY" and partstat is not None:
            return MeetingReply(
                partstat=partstat,
                attendee=address,
                uid=event.get("uid", ""),
                recurrence_id=event.get("recurrenceid", ""),
                sequence=sequence_of(event),
                dtstamp=dtstamp_of(event),
                importance=event.get("importance"),
            )
    return None


def _legacy_method(raw: bytes) -> str:
    try:
        message = parse_bytes(raw, DEFAULT_POLICY)
        for text, param_method in _walk_calendar_parts(message):
            method = _method_of(parse_vcalendar(text), param_method)
            if method:
                return method
    except Exception:  # noqa: BLE001 - as the function it copies
        pass
    return ""


def _report_with_an_invitation() -> bytes:
    """A bounce (multipart/report) that carries a calendar part of its own, beside the original."""
    invite = imip_shapes.outlook_mail(OWNER, uid="outlook-1")
    return (
        b"From: MAILER-DAEMON@example.net\r\nTo: alice@example.com\r\nSubject: Undelivered\r\n"
        b"Message-ID: <dsn@example.net>\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/report; report-type=delivery-status; boundary="rep"\r\n\r\n'
        b"--rep\r\nContent-Type: text/calendar; method=REQUEST; charset=utf-8\r\n\r\n"
        b"BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:in-report\r\n"
        b"DTSTART:20261020T110000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        b"--rep\r\nContent-Type: message/rfc822\r\n\r\n" + invite + b"\r\n--rep--\r\n"
    )


def _forwarded_invitation() -> bytes:
    """A note that forwards an invitation as a message/rfc822 part: never entered."""
    invite = imip_shapes.outlook_mail(OWNER, uid="outlook-1")
    return (
        b"From: Dan <dan@example.net>\r\nTo: alice@example.com\r\nSubject: FW: invite\r\n"
        b"Message-ID: <fwd@example.net>\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="fw"\r\n\r\n'
        b"--fw\r\nContent-Type: text/plain\r\n\r\nsee below\r\n"
        b"--fw\r\nContent-Type: message/rfc822\r\n\r\n" + invite + b"\r\n--fw--\r\n"
    )


def _automatic_invitation() -> bytes:
    """An invitation marked ``Auto-Submitted: auto-generated``: the extractors read nothing from it,
    ``scheduling_method`` reads the mail as it is."""
    raw = imip_shapes.outlook_mail(OWNER, uid="outlook-1")
    head, _, body = raw.partition(b"\n\n")
    return head + b"\nAuto-Submitted: auto-generated\n\n" + body


def _ics_without_method() -> bytes:
    return (
        b"From: Dan <dan@example.net>\r\nTo: alice@example.com\r\nSubject: An event\r\n"
        b"Message-ID: <ics@example.net>\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: text/calendar; charset=utf-8\r\n\r\n"
        b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:plain-ics\r\nDTSTART:20261020T110000Z\r\n"
        b"END:VEVENT\r\nEND:VCALENDAR\r\n"
    )


#: name -> (message, the extractors that answer, the scheduling method)
SHAPES: dict[str, tuple[bytes, tuple[str, ...], str]] = {
    "plain note": (mf.message(mf.text("plain", "hello")), (), ""),
    "Outlook invitation": (
        imip_shapes.outlook_mail(OWNER, uid="outlook-1"),
        ("request",),
        "REQUEST",
    ),
    "Google invitation": (imip_shapes.google_mail(OWNER, uid="google-1"), ("request",), "REQUEST"),
    "Apple invitation": (imip_shapes.apple_mail(OWNER, uid="apple-1"), ("request",), "REQUEST"),
    "cancellation": (
        imip_shapes.outlook_mail(OWNER, uid="outlook-1", method="CANCEL"),
        ("cancel",),
        "CANCEL",
    ),
    "answer": (
        imip_shapes.outlook_mail(OWNER, uid="outlook-1", method="REPLY"),
        ("reply",),
        "REPLY",
    ),
    "proposal": (
        imip_shapes.outlook_mail(OWNER, uid="outlook-1", method="COUNTER"),
        ("counter",),
        "COUNTER",
    ),
    "all-day invitation": (
        imip_shapes.date_invitation_mail(
            ["DTSTART;VALUE=DATE:20261020", "DTEND;VALUE=DATE:20261021", "UID:all-day-1"],
            to=OWNER,
        ),
        ("request",),
        "REQUEST",
    ),
    "a bounce holding a calendar part": (_report_with_an_invitation(), (), "REQUEST"),
    "a forwarded invitation": (_forwarded_invitation(), (), ""),
    "an automatic invitation": (_automatic_invitation(), (), "REQUEST"),
    "a calendar part that names no method": (_ics_without_method(), (), ""),
}


@pytest.mark.parametrize("name", list(SHAPES))
def test_the_extractors_and_scheduling_method_answer_as_before(name: str) -> None:
    raw, answering, method = SHAPES[name]

    assert extract_meeting_request(raw) == _legacy_request(raw)
    assert extract_meeting_cancellation(raw) == _legacy_cancellation(raw)
    assert extract_meeting_counter(raw) == _legacy_counter(raw)
    assert extract_meeting_reply(raw) == _legacy_reply(raw)
    assert scheduling_method(raw) == _legacy_method(raw)
    # and the shapes say what they are meant to
    assert (
        tuple(
            kind
            for kind, found in (
                ("request", extract_meeting_request(raw)),
                ("cancel", extract_meeting_cancellation(raw)),
                ("counter", extract_meeting_counter(raw)),
                ("reply", extract_meeting_reply(raw)),
            )
            if found is not None
        )
        == answering
    )
    assert scheduling_method(raw) == method


@pytest.mark.parametrize("name", list(SHAPES))
def test_one_walk_of_the_calendar_parts_gives_all_five_answers(name: str) -> None:
    raw, _answering, _method = SHAPES[name]

    calendar = read_calendar(raw)

    assert calendar.request == extract_meeting_request(raw)
    assert calendar.cancellation == extract_meeting_cancellation(raw)
    assert calendar.counter == extract_meeting_counter(raw)
    assert calendar.reply == extract_meeting_reply(raw)
    assert calendar.method == scheduling_method(raw)


def test_one_walk_parses_the_message_once() -> None:
    with lock_probe(threshold=1_000) as probe:
        read_calendar(imip_shapes.outlook_mail(OWNER, uid="outlook-1"))

    probe.assert_whole_parses(1)


# --------------------------------------------------------------------------- #
# oof.py: the loop guards from the header block and the walk
# --------------------------------------------------------------------------- #


def _with_header(extra: str, *, content_type: str | None = None, body: str = "Hello\r\n") -> bytes:
    head = (
        "From: Olivia <olivia@remote.example>\r\nTo: alice@example.com\r\nSubject: Hi\r\n"
        "Message-ID: <guards@remote.example>\r\nMIME-Version: 1.0\r\n"
    )
    head += f"Content-Type: {content_type or 'text/plain; charset=utf-8'}\r\n"
    return (head + extra + "\r\n" + body).encode()


#: name -> (message, whether OOF must stay silent)
GUARDS: dict[str, tuple[bytes, bool]] = {
    "a plain note": (_with_header(""), False),
    "Auto-Submitted auto-replied": (_with_header("Auto-Submitted: auto-replied\r\n"), True),
    "Auto-Submitted no": (_with_header("Auto-Submitted: no\r\n"), False),
    "Auto-Submitted NO, padded": (_with_header("Auto-Submitted:  No \r\n"), False),
    "multipart/report": (
        _with_header(
            "", content_type='multipart/report; report-type=delivery-status; boundary="b"'
        ),
        True,
    ),
    "Precedence bulk": (_with_header("Precedence: bulk\r\n"), True),
    "Precedence List, upper case": (_with_header("Precedence: List\r\n"), True),
    "Precedence junk": (_with_header("Precedence: junk\r\n"), True),
    "Precedence first-class": (_with_header("Precedence: first-class\r\n"), False),
    "null Return-Path": (_with_header("Return-Path: <>\r\n"), True),
    "real Return-Path": (_with_header("Return-Path: <olivia@remote.example>\r\n"), False),
    "X-Auto-Response-Suppress All": (_with_header("X-Auto-Response-Suppress: All\r\n"), True),
    "X-Auto-Response-Suppress DR, OOF": (
        _with_header("X-Auto-Response-Suppress: DR, OOF\r\n"),
        True,
    ),
    "X-Auto-Response-Suppress DR": (_with_header("X-Auto-Response-Suppress: DR\r\n"), False),
    "List-Id": (_with_header("List-Id: <team.lists.example>\r\n"), True),
    "a calendar REQUEST": (imip_shapes.outlook_mail(OWNER, uid="outlook-1"), True),
    "a calendar REPLY": (imip_shapes.outlook_mail(OWNER, uid="outlook-1", method="REPLY"), True),
    "a calendar part with no method": (_ics_without_method(), False),
    "a forwarded invitation": (_forwarded_invitation(), False),
    "LF line ends": (_with_header("Precedence: bulk\r\n").replace(b"\r\n", b"\n"), True),
    "no blank line at all": (b"From: a@b.example\r\nPrecedence: list", True),
}


def _legacy_suppresses(raw: bytes) -> bool:
    """``oof._suppresses_auto_reply`` as it was: the whole message parsed under compat32, then the
    scheduling method read from a second parse."""
    message = parse_bytes(raw, COMPAT32_POLICY)
    auto_submitted = message.get("Auto-Submitted")
    if auto_submitted is not None and auto_submitted.strip().lower() != "no":
        return True
    if message.get_content_type() == "multipart/report":
        return True
    precedence = message.get("Precedence")
    if precedence is not None and precedence.strip().lower() in {"bulk", "list", "junk"}:
        return True
    return_path = message.get("Return-Path")
    if return_path is not None and return_path.strip() == "<>":
        return True
    suppress = message.get("X-Auto-Response-Suppress")
    if suppress is not None:
        tokens = {token.strip().lower() for token in suppress.split(",")}
        if "all" in tokens or "oof" in tokens:
            return True
    if message.get("List-Id") is not None:
        return True
    return bool(scheduling_method(raw))


@pytest.mark.parametrize("name", list(GUARDS))
def test_the_loop_guards_answer_as_before(name: str) -> None:
    raw, silent = GUARDS[name]

    assert _legacy_suppresses(raw) is silent
    assert _suppresses_auto_reply(raw) is silent


@pytest.mark.parametrize("name", list(GUARDS))
def test_the_loop_guards_from_the_header_block_and_the_walk_are_the_same_answer(name: str) -> None:
    raw, silent = GUARDS[name]

    assert _suppresses_auto_reply(raw, read_calendar(raw).method) is silent


def test_a_header_only_reading_never_parses_the_whole_message() -> None:
    """The guards read the header block; only the scheduling method may read the body (and not at
    all when a header already answers)."""
    raw = _big_note(headers={"Precedence": "bulk"})

    with lock_probe() as probe:
        assert _suppresses_auto_reply(raw) is True

    probe.assert_whole_parses(0)


def test_a_header_the_guards_cannot_read_never_fails_the_preparation(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    """A raw 8-bit byte in ``Precedence`` makes the guard raise. That has only ever happened when
    OOF is on, inside the hook's savepoint, and the mail is delivered all the same: preparing a
    delivery must not move that failure out of the savepoint (or into every mailbox's mail)."""
    raw = (
        b"From: olivia@remote.example\r\nTo: alice@example.com\r\nSubject: hi\r\n"
        b"Message-ID: <x@remote.example>\r\nPrecedence: b\xfclk\r\n\r\nbody\r\n"
    )
    with pytest.raises(AttributeError):
        _suppresses_auto_reply(raw)

    prepared = prepare_delivery(raw)  # does not raise

    assert prepared.suppresses_auto_reply is None
    with session_scope(factory) as session:
        _users(session, OWNER, PEER)
        _oof_on(session)  # alice: the guard is reached and fails, as it always did
        with caplog.at_level(logging.ERROR, logger=TNEF_LOGGER):
            item = deliver(session, _mailbox(session, OWNER), raw)
        assert item.folder.special_role == SpecialFolder.INBOX.value
        assert session.scalars(select(OutboundMessage)).all() == []
        assert any(
            r.getMessage().startswith("delivery hook failed for mailbox") for r in caplog.records
        )
        caplog.clear()
        # bob has OOF off: no guard is ever asked, and nothing is logged
        with caplog.at_level(logging.ERROR, logger=TNEF_LOGGER):
            deliver(session, _mailbox(session, PEER), raw)
        assert caplog.records == []


# --------------------------------------------------------------------------- #
# The seam: deliver() is both halves
# --------------------------------------------------------------------------- #


def test_deliver_is_prepare_then_store(factory: sessionmaker[Session]) -> None:
    raw = imip_shapes.outlook_mail(OWNER, uid="outlook-1")
    with session_scope(factory) as session:
        _users(session, OWNER, REFERENCE_OWNER)
        whole = deliver(session, _mailbox(session, OWNER), raw, received_at=RECEIVED)
        halves = store_delivery(
            session, _mailbox(session, REFERENCE_OWNER), prepare_delivery(raw), received_at=RECEIVED
        )
        assert _rows(whole) == _rows(halves)


def test_preparing_touches_no_database(factory: sessionmaker[Session]) -> None:
    """``prepare_delivery`` takes no session; with an engine alive in the process it still makes
    no transaction."""
    with session_scope(factory) as session:
        _users(session, OWNER)
    with lock_probe() as probe:
        prepare_delivery(imip_shapes.outlook_mail(OWNER, uid="outlook-1"))
    assert probe.transactions == []
