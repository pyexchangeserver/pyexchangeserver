"""The targets for every way a message is sent, as tests of the suite.

There are two targets for every way a message is sent: the message is read ONCE (one
whole-message parse), and a send never holds more than 3 x the message in memory, at 8 MiB of
photos. The earlier work met them; these are the gates that keep them met, so that a later change
cannot quietly undo them. (The third target, the canary
``tests/security/dos/test_dos_send_attachment_memory_multiplier.py``, passed and joined the
suite by leaving ``_OPEN_FINDINGS`` in ``tests/security/conftest.py``.) They are gates,
not failing-first tests: they fail on the code before that work (4c66b45), where a send read its
message 4 to 8 times and held 12 to 16 x of it, and pass once a path meets its target. A failure
names the path, its multiple at once and the two parts, and its multiple with each part at its own
peak. The paths are the copy map's: the phone's SendMail,
SmartReply and SmartForward; the Mac's CreateItem (SendOnly, SendAndSaveCopy, and its pair of
requests); SendItem; the web's Send; SMTP submission on 587/465 and the authenticated port 25 (the
scanner); inbound delivery; and a rule's forward, redirect and reply.

* **One whole parse per path.** ``test_one_reading.py`` pins the parses of every path of
  ``PATHS``, at 1 MiB and at 8 MiB of photos, and the reason wherever the count is not one (see
  ``TWO_READS`` and ``UNREAD``). The paths it has no entry for are ``EXTRA_PATHS``: a rule's REPLY
  (``replyWithMessage``) is pinned here, and the later sends (replies and forwards,
  UpdateItem with a sending disposition, the web's reply and forward) in
  ``test_untested_paths.py``.
* **The peak of each path** (``test_a_send_peaks_at_three_times_its_message_or_less``): the most
  memory a send holds AT ONCE above what it held before it began, at most ``TARGET`` (3.0) x the
  message, with the request built before the count starts. Python's memory (``tracemalloc``, every
  thread) and SQLite's own (``sqlite3_memory_highwater``, which ``tracemalloc`` cannot see: SQLite
  copies what it is asked to bind, rebuilds the record of a row it updates, and keeps its page
  cache) are counted together, statement by statement. The send is cut into phases at every SQL
  statement its engines execute and at every commit and rollback (:class:`Phases`). In each phase
  both peaks are read: Python's is reset at the cut, so a phase begins at the level the one before
  it left, and SQLite's has a window of ``write_lock_probe`` of its own, which hands its peak on to
  the probe around the whole send. The phase's figure is Python's peak above where Python stood when
  the send began, plus SQLite's above where it stood. Every instant of the send lies in one phase,
  and the two together at that instant are no more than that phase's figure, so the largest over the
  phases is never below what the two held at once. A memory held across statements counts in every
  phase it is held in (the self-tests below pin it), so the cuts cannot hide a coincidence of
  Python's peak and SQLite's. The figure is stricter than the earlier stand-in, which counts Python
  alone, and below the sum of the two global peaks (each at its own) wherever they come in different
  phases (the web Send's 1.8 MiB of SQLite, in the statements that delete the draft's files, comes
  long after its Python peak); both are in the failure message and in the table. The message is the
  largest one the send stored (:func:`largest_stored_message`), not the size a maker declares. This
  is the suite's quick stand-in; the real pass mark is the harness's resident memory and the
  cgroup's peak. The clients are in the process (the test client posts the request; the SMTP handler
  is handed its envelope), so what they allocate while the send runs is counted: the server alone
  holds less.
* **The paths are the one reading's.** ``PATHS`` and its makers are imported, so a path added
  there is gated here without a line of this file, and ``test_every_send_path_is_gated`` fails
  if one is taken out.
* **The sends outside the copy map** (``EXTRA_PATHS``). The sends that compose and submit inside the
  request's write transaction, which the earlier work left there, were not in the copy map and
  missed the target when this file was written (EWS ReplyToItem and ForwardItem 3.2 to 3.3 x,
  UpdateItem with a sending disposition 4.8 x, the web's Send of a forward 4.0 x, at 8 MiB of
  photos); later work
  brought them to it and they are gated here: EWS ReplyToItem and ForwardItem (SendOnly and
  SendAndSaveCopy: 2.2 to 2.3 x), UpdateItem with a sending disposition of a draft it edited
  (2.0 to 2.1 x), and the web's Send of a reply and of a forward (2.2 to 2.3 x).
* **A draft stored with LF line ends** (``EXTRA_PATHS``). A draft the server composed
  itself (a structured CreateItem) is stored LF, and EWS SendItem or UpdateItem (the draft marked
  read) sends it without editing it: the stored MIME is read for the decision, and its wire copy,
  which is CRLF and so a message of its own, is read again. They held the stored MIME, the first
  reading's decoded photos, the wire copy and the second reading together: 3.56 to 3.77 x at 8 MiB
  of photos, three runs, the same to 0.001 x. The first reading and the stored MIME are let go of
  before the copy is read (and the reading before it is made): 2.12 to 2.33 x. Two whole parses
  each, with the reason in ``TWO_READS``.
* **A client's MIME with LF line ends** (``EXTRA_PATHS``). A client other than Apple's
  writes LF. EAS SendMail and EWS CreateItem read the client's message and then its wire copy
  (CRLF, the Bcc header gone), which is a message of its own: the client's reading (the decoded
  photos, 0.7 x) stood beside the client's message, the wire copy and the new reading, 3.56 x
  (EAS), 3.57 x (CreateItem SendOnly) and 3.58 x (SendAndSaveCopy) at 8 MiB of photos. The callers
  hand the message and its reading over and the preparation lets the reading go before the copy is
  read: 2.83 x (EAS) and 2.85 x (CreateItem SendOnly). The Sent copy of a SendAndSaveCopy is the
  client's message and needs its reading, whose files are the wire copy's files again: they are
  set aside while the wire copy is read and put back from its reading (``createitem._set_aside``):
  2.86 x. Two whole parses each, with the reason in ``TWO_READS``.
* **A large text part**. The reading of a message that is one text part of megabytes
  was 14.9 x the message at 8 MiB (lines of three characters; 4.7 x for lines of 76, 11.1 x beyond
  Latin-1, 15.9 x in a multipart): a line object for each line, the text made three times, and the
  preview built of a piece for each word. A text part is now taken out of the stream as a run of
  its lines (``headerguard._Runs.add_text``) and read from the message itself: 1.0 to 2.0 x. The
  gates: ``test_a_large_text_part_is_read_at_three_times_its_message_less_a_margin`` (the reading
  alone, three shapes) and the four sends of ``EXTRA_PATHS`` that carry **a text file attached**
  (``inbound_text_file``, ``smtp_587_text_file``, ``eas_sendmail_text_file``,
  ``ews_sendonly_text_file``: 11.8 to 12.8 x before, 1.1 to 2.7 x). A text BODY is not gated as a
  send: its row's ``body`` column is a TEXT parameter of the INSERT of the item, where SQLite holds
  the text twice (the copy it makes of what is bound, and the record it builds: 1.96 x the message
  in the paths, 2.24 x for the INSERT of 8 MiB alone) beside the 1 x that Python holds for the
  text. That is 3.0 x at the least, and **4.0 x on every path**: Python holds the message that is
  stored (it is written into the row's blob right after the INSERT, so it is alive at that
  statement) and the text, 2.0 x, and SQLite 2.0 x. The MSA's 3.00 x was taken for the
  floor and the 4.0 x of port 25, EAS and EWS for a second copy of the message that a transport
  holds beside the stored one (port 25: the stamped copy, ``smtp/inbound.py``; EAS: the opaque
  MIME of the request, ``eas/wbxml.py``; EWS: the decoded MimeContent,
  ``ews/operations/createitem.py``). A search for that copy to let go before the
  statement found none: each of them IS the stored message, the very bytes the commit writes
  (an allocation trace at the INSERT shows two blocks of the message's size, the message and the
  text). The MSA's 3.00 x is the harness's: it hands the handler the test's own bytes, which are
  not new memory in the count; a message that arrives as new memory, as aiosmtpd's content does
  (``make_text_file_send(..., fresh=True)``), measures 4.0 x as the others do. A real second copy
  exists where the client's message is another message than the stored one (a Bcc header that the
  wire message loses, a From that the gate rewrites): it stood beside the wire message, the text
  and SQLite's two, 5.0 x with a Bcc header on the MSA, EAS and EWS; it is let go of before the
  commit now (EAS: the request's ``Mime`` element and the facts; EWS SendOnly: the prepared item's
  message; the MSA: the message and its reading): 4.0 x.
  ``test_a_text_body_costs_python_twice_its_message_at_its_insert`` pins what Python holds there,
  so that no transport adds a copy to it. The reading of the same messages is 1.0 to 2.0 x. Only a
  body that is not bound as a TEXT parameter, or not held in Python beside the message that holds
  it, could be under the target, and ``item.body`` is searched and measured in SQL (``substr``,
  ``length``, ``LIKE``), so what a client sees would change with it (the blob store's work).
* **More text shapes**. A review measured what was left, in shapes any
  sender on port 25 chooses, and the gates take them in: the reading alone
  (``TEXT_READINGS``) and the structure check every door makes (``HeaderLimits.check``,
  ``CHECKED_TEXTS``). At 8 MiB, in multiples of the message, on 6bfbeea and now: a forwarded
  message whose text is large 13.9 x, 1.6 x; a body of CRLFs 26.6 x, 1.5 x; a multipart preamble
  11.8 x, 0.3 x; a multipart whose root has a second Content-Type 11.8 x through the door (the
  counter was unsure of it and the message was checked again with line objects), 2.0 x; one line
  6.3 x, 2.0 x; a part that is no text (``application/octet-stream``, 7bit) 11.8 x, 1.0 x. The
  check alone of a multipart with a large text part: 11.8 x, 0.1 to 0.3 x. Measured and left
  for the next bullet: a leaf that declares base64 over lines that are not base64
  runs, a uuencoded text, 480 parts of 17 KiB.
* **The shapes left over**, in the same two gates. At 8 MiB, in multiples of the
  message, on c924128 and now: a text part that declares base64 over lines of three characters
  12.8 x, 0.9 x; over words 8.5 x, 1.0 x; over 8-bit bytes 28.4 x, 0.6 x (a part with a byte that
  is not ASCII in its text was left to the reader, which made the text of the whole part and cut
  it into lines); a file of base64 whose lines are of five widths 3.7 x, 0.8 x; with a blank
  between the groups 4.4 x, 0.7 x; whose last group is cut 5.4 x, 1.1 x; all on one line 3.0 x,
  2.0 x (the input held the pieces of the line, the text they make, the line cut from it, a copy
  of it without its line end and the join it makes of the lines); a uuencoded text 7.0 x, 1.5 x
  (the standard library's ``_decode_uu`` cuts the payload into a list of its lines; the reader
  decodes a line at a time, to the bytes the standard library gives); 480 text parts of 17 KiB
  2.9 x, 2.0 x (the reading held the text of every part twice while it joined them); a multipart
  that declares base64 over a preamble that looks like base64 2.0 x, 0.1 x; a forwarded multipart
  with a preamble and an epilogue of 4 MiB each 2.6 x, 1.6 x. A leaf that declares base64 is
  decoded from the pieces of the message a piece at a time (``headerguard._Runs.decode``), to the
  bytes the standard library's ``decode_b`` gives for every text. The structure check of these:
  0.1 to 1.0 x (480 parts, which the check keeps as 480 entities).
* **Not gated.** The Forwardees form of EAS SmartForward with a large comment: it reads none of a
  calendar item's attachments, but the comment is the message, and a text body of megabytes is
  not photo-shaped. Measured at 8 MiB of comment it is 8.9 x the message it sends (18.2 x and 21.1 x
  before two earlier fixes): the INSERT of its ``body`` column as above, and the
  request's own copy of the comment and the message beside its wire copy. It misses the target,
  so it has no gate here: a test that fails is not added (a bound on the comment is the way
  to bound it). That bound is now on it, 1 MiB; a send at the bound is held to its
  own limit in ``test_forwardees_cap.py`` (16.3 x the message, 17 MiB, for ordinary
  text; 37 x, 62 MiB, for the dearest text there is).

``PYX_GATES_TABLE=<file>`` appends a JSON line for every peak the tests below measure (the path,
the message, both figures and their parts, the phase that sets the one at once, the probe's own
reading of SQLite's peak, the whole parses and the phases), for the table of a report.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import gc
import json
import os
import random
import threading
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4
from xml.sax.saxutils import escape, quoteattr

import pytest
import pytest_asyncio
from aiosmtpd.smtp import Envelope
from sqlalchemy import Engine, event, func, select, text

from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
from pyexchangeserver.content.reading import MessageReading
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.security import hash_password
from pyexchangeserver.smtp.msa import MsaHandler
from pyexchangeserver.store import (
    InboxRule,
    Item,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_item,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import drafts
from pyexchangeserver.web.apps.mail.drafts import DraftData, Person
from sending.test_one_reading import (
    ALICE,
    BOB,
    CAROL,
    DAN,
    KIB,
    MIB,
    PASSWORD,
    PATHS,
    SENDER,
    SIZES,
    Maker,
    Rig,
    Send,
    World,
    _compose_request,
    _create_item,
    _eas_post,
    _ews_body,
    _ews_post,
    _inbound_send,
    _smtp_send,
    _smtp_session,
    _web_send_now,
    counted,
    ews_id,
    inbound_message,
    mailbox_of,
    photos_message,
    store,
)
from sending.test_one_reading import (
    rig_for as rig_for_2_07,  # noqa: F401 (``rig_for`` is made of it)
)
from write_lock_probe import _sqlite_counters, _SqliteWindow, lock_probe, sqlite_memory_available

#: What a send promises (peak memory of one send): at most three times the
#: message. That is one copy of the message, its decoded attachments (0.73 x) and SQLite's own copy
#: of the row being written; anything more is a copy kept by accident.
TARGET = 3.0

#: The size the gates run at, in MiB: the one-reading test's makers build a message of about
#: this many (a SmartForward's is 8 MiB of the source's photos as base64, so 10.9; a web
#: draft's is 8.2 of 6 MiB of files).
PHOTOS_MIB = 8

#: Argon2 is slow on purpose and every test seeds accounts: they share one hash of the password.
_PW_HASH = hash_password(PASSWORD)


@pytest.fixture(autouse=True)
def _cheap_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )


# --------------------------------------------------------------------------- #
# The path the one-reading test has no entry for: a rule's reply
# --------------------------------------------------------------------------- #


def reply_rule(world: World, address: str = BOB) -> None:
    """``address``'s Inbox rule: reply to what arrives with a template (``replyWithMessage``), a
    hidden item of the Inbox that the rule names by id."""
    with session_scope(world.factory) as session:
        mailbox = mailbox_of(session, address)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        template = create_item(
            session,
            folder=inbox,
            subject="Away",
            is_associated=True,
            body="I am away until Monday.\n",
            native_body_type=1,
        )
        session.flush()
        session.add(
            InboxRule(
                mailbox_id=mailbox.id,
                rule_id=uuid4().hex,
                display_name="reply",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps(
                    [{"replyWithMessage": encode_item_id(mailbox.id, template.mid)}]
                ),
            )
        )
        session.flush()


def queued_recipients(world: World) -> list[list[str]]:
    """The recipients of every message the world has queued to send, in order."""
    with session_scope(world.factory) as session:
        return [
            json.loads(row.envelope_to)
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


async def make_rule_reply(rig: Rig) -> Send:
    """Bob's rule replies to what arrives, and a message from outside is delivered to him. The
    reply is a small message composed from the template after the delivery's commit; the message
    that is measured is the large one that came in. A warm-up message of the same shape goes
    first, as on every path."""
    reply_rule(rig.world, BOB)
    await _inbound_send(rig.world, inbound_message(300 * KIB, to=BOB), (BOB,))
    raw = inbound_message(rig.mib * MIB, to=BOB, seed=4)
    return Send(lambda: _inbound_send(rig.world, raw, (BOB,)), len(raw))


# --------------------------------------------------------------------------- #
# The paths outside the copy map: EWS replies and forwards, UpdateItem
# with a sending disposition, the web's reply and forward
# --------------------------------------------------------------------------- #


def respond_body(element: str, item_id: str, disposition: str, to: tuple[str, ...]) -> bytes:
    """A CreateItem of a response object (``ReplyToItem`` or ``ForwardItem``) for the message
    ``item_id``, sent as ``disposition``: the new text, and the recipients a forward is given."""
    recipients = (
        "<t:ToRecipients>"
        + "".join(f"<t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox>" for a in to)
        + "</t:ToRecipients>"
        if to
        else ""
    )
    return _ews_body(
        f'<m:CreateItem MessageDisposition="{disposition}"><m:Items><t:{element}>{recipients}'
        '<t:NewBodyContent BodyType="Text">Thanks, more below.</t:NewBodyContent>'
        f"<t:ReferenceItemId Id={quoteattr(item_id)}/></t:{element}></m:Items></m:CreateItem>"
    )


def inbox_source(world: World, size: int, seed: int) -> Item:
    """A message with photos that came to Alice from outside: what a reply or a forward answers."""
    raw = photos_message(size, to=ALICE, sender=SENDER, seed=seed)
    return store(world, raw, SpecialFolder.INBOX)


async def make_ews_response(rig: Rig, element: str, disposition: str) -> Send:
    """A ReplyToItem or ForwardItem of a message of 8 MiB of photos (a warm-up one of 300 KiB
    first). The reply is a few hundred bytes and the forward carries the photos: what is measured is
    the larger message the send stores, and what the source's UPDATE (marking it answered) finds
    alive."""
    client = rig.client
    assert client is not None
    to = (CAROL,) if element == "ForwardItem" else ()
    warm = inbox_source(rig.world, 300 * KIB, 9)
    await _ews_post(client, respond_body(element, ews_id(rig.world, warm), disposition, to))
    source = inbox_source(rig.world, rig.mib * MIB, 2)
    body = respond_body(element, ews_id(rig.world, source), disposition, to)
    return Send(lambda: _ews_post(client, body), source.size or 0)


def update_body(item_id: str, disposition: str, subject: str) -> bytes:
    """An UpdateItem that gives the draft ``item_id`` a new subject and sends it as ``disposition``:
    the draft's MIME is composed again from its rows, and sent."""
    return _ews_body(
        f'<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="{disposition}">'
        "<m:ItemChanges><t:ItemChange>"
        f"<t:ItemId Id={quoteattr(item_id)}/>"
        '<t:Updates><t:SetItemField><t:FieldURI FieldURI="item:Subject"/>'
        f"<t:Message><t:Subject>{escape(subject)}</t:Subject></t:Message>"
        "</t:SetItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


async def make_ews_update_send(rig: Rig, disposition: str) -> Send:
    """An UpdateItem with a sending disposition of a draft of 8 MiB of photos, whose new subject
    makes the server write its MIME again (a warm-up draft of 300 KiB first)."""
    client = rig.client
    assert client is not None

    def draft(size: int, seed: int) -> Item:
        raw = photos_message(size, to=f"{BOB}, {CAROL}", sender=ALICE, seed=seed)
        return store(rig.world, raw, SpecialFolder.DRAFTS)

    warm = draft(300 * KIB, 9)
    await _ews_post(client, update_body(ews_id(rig.world, warm), disposition, "Warm subject"))
    big = draft(rig.mib * MIB, 2)
    body = update_body(ews_id(rig.world, big), disposition, "Final subject")
    return Send(lambda: _ews_post(client, body), big.size or 0)


def web_answer_draft(
    world: World, original: Item, *, forward: bool
) -> tuple[int, int, DraftData, int]:
    """The draft of a reply to (or a forward of, with its eight photos) ``original``, saved the way
    the compose page saves it: ``(mailbox id, user id, DraftData, mid)``."""
    with session_scope(world.factory) as session:
        mailbox = mailbox_of(session, ALICE)
        mailbox_id, user_id = mailbox.id, mailbox.owner_user_id
    data = DraftData(
        compose_id=uuid4().hex,
        sender="",
        to=(Person("", CAROL if forward else SENDER),),
        cc=(),
        bcc=(Person("", DAN),),
        subject="Fwd: Photos" if forward else "Re: Photos",
        body=drafts.clean_body("<p>Thanks</p>"),
        in_reply_to="" if forward else "<m2@example.com>",
        references="" if forward else "<m2@example.com>",
        source=f"{104 if forward else 102}:{original.mid}",
        forward_from=original.mid if forward else None,
        forward_keep=tuple(range(8)) if forward else (),
    )
    with session_scope(world.factory) as session:
        saved = drafts.save_draft(session, mailbox_id, user_id, data, mid=None, change_number=None)
    assert saved.status == "ok" and saved.mid is not None, saved
    return mailbox_id, user_id, data, saved.mid


async def make_web_answer(rig: Rig, forward: bool) -> Send:
    """The web's Send of a reply to, or of a forward of, a message of 8 MiB of photos (a warm-up
    one of 300 KiB first): the Send marks the original answered, which rebuilds its row."""
    warm = inbox_source(rig.world, 300 * KIB, 9)
    _web_send_now(rig.world, web_answer_draft(rig.world, warm, forward=forward))
    original = inbox_source(rig.world, rig.mib * MIB, 2)
    draft = web_answer_draft(rig.world, original, forward=forward)
    return Send(lambda: asyncio.to_thread(_web_send_now, rig.world, draft), original.size or 0)


# --------------------------------------------------------------------------- #
# A draft stored with LF line ends
# --------------------------------------------------------------------------- #


def lf_draft(world: World, size: int, seed: int) -> Item:
    """A draft in Alice's Drafts of about ``size`` bytes of photos (eight of them, to Bob and
    Carol) stored with LF line ends, as the composer writes the MIME of a draft the server made
    itself (a structured CreateItem, ``compose_from_store``: LF). The rows say what the MIME says,
    so a send relays it as it is stored and edits nothing in it; the wire message is that MIME with
    its line ends made CRLF, a message of its own (1.3 % longer) that the stored one cannot be read
    for."""
    raw = photos_message(size, to=f"{BOB}, {CAROL}", sender=ALICE, seed=seed)
    return store(world, raw.replace(b"\r\n", b"\n"), SpecialFolder.DRAFTS)


async def make_ews_lf_senditem(rig: Rig, *, save: bool) -> Send:
    """A SendItem of a draft of 8 MiB of photos stored with LF line ends (:func:`lf_draft`), as the
    Mac sends the drafts it made with a structured CreateItem (a warm-up draft of 300 KiB first).
    ``save``: ``SaveItemToFolder`` (the Sent copy is filed from the wire message)."""
    client = rig.client
    assert client is not None
    saved: list[Item] = []

    def request(size: int, seed: int) -> bytes:
        draft = lf_draft(rig.world, size, seed)
        saved.append(draft)
        return _ews_body(
            f'<m:SendItem SaveItemToFolder="{"true" if save else "false"}"><m:ItemIds>'
            f'<t:ItemId Id="{ews_id(rig.world, draft)}"/></m:ItemIds></m:SendItem>'
        )

    await _ews_post(client, request(300 * KIB, 9))
    body = request(rig.mib * MIB, 2)
    return Send(lambda: _ews_post(client, body), saved[-1].size or 0)


def flag_body(item_id: str, disposition: str) -> bytes:
    """An UpdateItem that marks the draft ``item_id`` read, a change the MIME does not carry, and
    sends it as ``disposition``: the stored MIME is what goes out."""
    return _ews_body(
        f'<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="{disposition}">'
        "<m:ItemChanges><t:ItemChange>"
        f"<t:ItemId Id={quoteattr(item_id)}/>"
        '<t:Updates><t:SetItemField><t:FieldURI FieldURI="message:IsRead"/>'
        "<t:Message><t:IsRead>true</t:IsRead></t:Message>"
        "</t:SetItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


async def make_ews_lf_update_send(rig: Rig, disposition: str) -> Send:
    """An UpdateItem that marks a draft of 8 MiB of photos read and sends it as ``disposition``,
    the draft stored with LF line ends (:func:`lf_draft`; a warm-up draft of 300 KiB first)."""
    client = rig.client
    assert client is not None
    warm = lf_draft(rig.world, 300 * KIB, 9)
    await _ews_post(client, flag_body(ews_id(rig.world, warm), disposition))
    big = lf_draft(rig.world, rig.mib * MIB, 2)
    body = flag_body(ews_id(rig.world, big), disposition)
    return Send(lambda: _ews_post(client, body), big.size or 0)


# --------------------------------------------------------------------------- #
# A large text part
# --------------------------------------------------------------------------- #

#: The margin the gates of a text part keep over the target: 3 x the message, less 5 %.
TEXT_MARGIN = TARGET * 0.95


def text_message(
    size: int,
    *,
    sender: str,
    seed: int,
    row: bytes = b"abc\r\n",
    shape: str = "part",
    bcc: str | None = None,
) -> bytes:
    """A message of about ``size`` bytes made of ``row`` repeated (lines of three characters, the
    shape the parser held 14.9 x of): ``shape`` ``"part"`` is one text part, ``"multipart"`` a note,
    a text part and a small file (the table of the LF drafts), ``"file"`` a note and a text file
    attached to it (a named part of ``text/plain``: an attachment, not the body). The later ones:
    ``"forward"`` a note and a forwarded message (a ``message/rfc822``) whose text is the rows,
    ``"preamble"`` a multipart whose preamble is the rows, before a note, and ``"two types"`` a
    multipart of a note and a text part whose root has a second ``Content-Type`` field,
    ``"octet"`` a note and a part of ``application/octet-stream`` (7bit) whose lines are the
    rows. ``bcc``: a Bcc header, which the wire message loses (so that it is another message
    than the client's)."""
    head = (
        f"From: Olivia <{sender}>\r\nTo: {BOB}\r\n"
        + (f"Bcc: {bcc}\r\n" if bcc else "")
        + f"Subject: text {seed}\r\n"
        f"Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <text-{seed}@remote.example>\r\n"
        "MIME-Version: 1.0\r\n"
    )
    body = row * max(1, size // len(row))
    if shape == "part":
        return (
            head
            + "Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: 8bit\r\n\r\n"
        ).encode() + body
    note = "--B0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nThe notes follow.\r\n"
    multipart_head = 'Content-Type: multipart/mixed; boundary="B0"\r\n'
    if shape == "forward":
        forwarded = (
            b"--B0\r\nContent-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n"
            b"From: in@remote.example\r\nSubject: in\r\nContent-Type: text/plain; charset=utf-8\r\n"
            b"Content-Transfer-Encoding: 8bit\r\n\r\n"
        )
        return (
            (head + multipart_head + "\r\n" + note).encode() + forwarded + body + b"\r\n--B0--\r\n"
        )
    if shape == "preamble":
        return (head + multipart_head + "\r\n").encode() + body + (note + "--B0--\r\n").encode()
    if shape == "two types":
        return (
            (head + multipart_head + "Content-Type: text/plain\r\n\r\n" + note).encode()
            + b"--B0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
            + body
            + b"\r\n--B0--\r\n"
        )
    if shape == "octet":
        return (
            (head + multipart_head + "\r\n" + note).encode()
            + b"--B0\r\nContent-Type: application/octet-stream\r\n"
            + b"Content-Transfer-Encoding: 7bit\r\n"
            + b'Content-Disposition: attachment; filename="blob.bin"\r\n\r\n'
            + body
            + b"\r\n--B0--\r\n"
        )
    if shape == "file":
        part = (
            b"--B0\r\nContent-Type: text/plain; name=log.txt\r\n"
            b'Content-Disposition: attachment; filename="log.txt"\r\n\r\n'
        )
        tail = b"\r\n--B0--\r\n"
    else:
        part = b"--B0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
        tail = (
            b"--B0\r\nContent-Type: image/png\r\nContent-Transfer-Encoding: base64\r\n"
            b'Content-Disposition: attachment; filename="p.png"\r\n\r\n' + b"QUJD" * 19 + b"\r\n"
            b"--B0--\r\n"
        )
    return (
        (head + 'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n' + note).encode()
        + part
        + body
        + tail
    )


# --------------------------------------------------------------------------- #
# The text shapes left over
# --------------------------------------------------------------------------- #

_TEXT_HEAD = (
    f"From: Olivia <{SENDER}>\r\nTo: {BOB}\r\nSubject: text 1\r\n"
    "Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <text-1@remote.example>\r\n"
    "MIME-Version: 1.0\r\n"
)
_NOTE = "--B0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nThe notes follow.\r\n"
_MIXED = 'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n'
_B64_LINE = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/\r\n"


def base64_text_message(size: int, row: bytes) -> bytes:
    """ONE text part that declares base64 over ``row`` repeated, in a number of rows whose
    characters are whole groups of four where ``row`` is three characters (``b"abc\\r\\n"``): the
    lines are no base64 runs of one width, and a lot of them (lines of three characters were
    12.8 x the message, words 8.5 x, 8-bit bytes 28.4 x)."""
    rows = size // len(row) // 4 * 4
    return (
        _TEXT_HEAD
        + "Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: base64\r\n\r\n"
    ).encode() + row * rows


def base64_file_message(
    size: int, *, spaced: bool = False, cut: int = 0, one_line: bool = False
) -> bytes:
    """A note and a file attached as base64 whose lines are of five widths chosen at random (an
    ordinary attachment is one width), the text of the file ``size`` bytes: ``spaced`` a blank
    between the groups of four characters (junk the decode discards), ``cut`` characters off the
    end (a last group that is cut, or, for 3, one character more than whole groups), ``one_line``
    all of it on one line."""
    rng = random.Random(5)
    encoded = base64.b64encode(rng.randbytes(size * 3 // 4))
    if cut:
        encoded = encoded[:-cut]
    if spaced:
        encoded = b" ".join(encoded[at : at + 4] for at in range(0, len(encoded), 4))
    lines = []
    at = 0
    while at < len(encoded):
        width = len(encoded) if one_line else rng.choice((72, 76, 68, 64, 60))
        lines.append(encoded[at : at + width])
        at += width
    return (
        (_TEXT_HEAD + _MIXED + _NOTE).encode()
        + b"--B0\r\nContent-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n"
        + b'Content-Disposition: attachment; filename="a.jpg"\r\n\r\n'
        + b"\r\n".join(lines)
        + b"\r\n--B0--\r\n"
    )


def uuencoded_text_message(size: int) -> bytes:
    """ONE text part that is uuencoded (``begin`` and ``end`` lines, 45 bytes a line): the standard
    library's decode cuts it into a list of its lines (7.0 x the message)."""
    text = (b"The quick brown fox jumps\r\n" * (size // 27 + 1))[: size * 45 // 62]
    lines = [
        binascii.b2a_uu(text[at : at + 45]).rstrip(b"\n") + b"\r\n"
        for at in range(0, len(text), 45)
    ]
    head = (
        _TEXT_HEAD
        + "Content-Type: text/plain; charset=utf-8\r\n"
        + "Content-Transfer-Encoding: x-uuencode\r\n\r\n"
    )
    return head.encode() + b"begin 644 f.txt\r\n" + b"".join(lines) + b"`\r\nend\r\n"


def many_parts_message(size: int, count: int = 480) -> bytes:
    """``count`` text parts of ``size / count`` bytes each (17 KiB at 8 MiB): the reading held the
    text of every part twice while it joined them (2.9 x)."""
    part = b"abc def\r\n" * max(1, size // count // 9)
    parts = b"".join(
        b"--B0\r\nContent-Type: text/plain\r\n\r\n" + part + b"\r\n" for _ in range(count)
    )
    return (_TEXT_HEAD + _MIXED).encode() + parts + b"--B0--\r\n"


def declared_multipart_message(size: int, *, edge: str) -> bytes:
    """A multipart that declares base64 and has ``edge`` (``preamble`` or ``epilogue``) made of
    lines that look like base64 (2.0 x the message: they were taken as runs of base64 and made the
    text again)."""
    lines = _B64_LINE * max(1, size // len(_B64_LINE))
    inner = b"--B0\r\nContent-Type: text/plain\r\n\r\nhi\r\n--B0--\r\n"
    top = (
        _TEXT_HEAD + _MIXED.replace("\r\n\r\n", "\r\nContent-Transfer-Encoding: base64\r\n\r\n")
    ).encode()
    return top + (lines + inner if edge == "preamble" else inner + lines)


def forwarded_multipart_message(size: int) -> bytes:
    """A note and a forwarded message (``message/rfc822``) whose multipart has a preamble and an
    epilogue of ``size / 2`` bytes each: the embedded message is written out whole to be an
    attachment, and the generator made the text of both (2.6 x the message)."""
    half = size // 2 // 5
    return (
        (_TEXT_HEAD + _MIXED + _NOTE).encode()
        + b"--B0\r\nContent-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n"
        + b"From: in@remote.example\r\nSubject: in\r\nMIME-Version: 1.0\r\n"
        + b"Content-Type: multipart/mixed; boundary=IN\r\n\r\n"
        + b"abc\r\n" * half
        + b"--IN\r\nContent-Type: text/plain\r\n\r\nx\r\n--IN--\r\n"
        + b"def\r\n" * half
        + b"\r\n--B0--\r\n"
    )


#: shape of a message read alone -> its maker: what is read at the end of SMTP's DATA, and by every
#: send path, is ``MessageReading.of``.
TEXT_READINGS: dict[str, Callable[[int], bytes]] = {
    "one part, lines of three characters": lambda size: text_message(size, sender=SENDER, seed=1),
    "one part beyond Latin-1": lambda size: text_message(
        size, sender=SENDER, seed=1, row="日本語\r\n".encode()
    ),
    "a multipart with a large part, lines of 76": lambda size: text_message(
        size, sender=SENDER, seed=1, row=b"x" * 76 + b"\r\n", shape="multipart"
    ),
    # (the shapes left at 5 to 27 x, from content any sender on port 25 chooses)
    "a forwarded message whose text is large, lines of three characters": lambda size: text_message(
        size, sender=SENDER, seed=1, shape="forward"
    ),
    "a body of CRLFs": lambda size: text_message(size, sender=SENDER, seed=1, row=b"\r\n"),
    "a multipart whose root has a second Content-Type": lambda size: text_message(
        size, sender=SENDER, seed=1, shape="two types"
    ),
    "a multipart preamble, lines of three characters": lambda size: text_message(
        size, sender=SENDER, seed=1, shape="preamble"
    ),
    "one line": lambda size: text_message(size, sender=SENDER, seed=1, row=b"x" * size),
    "a part that is no text, lines of three characters": lambda size: text_message(
        size, sender=SENDER, seed=1, shape="octet"
    ),
    # (what was left after that, at 2.0 to 28.4 x)
    "a text part that declares base64, lines of three characters": lambda size: base64_text_message(
        size, b"abc\r\n"
    ),
    "a text part that declares base64, words": lambda size: base64_text_message(
        size, b"abc def\r\n"
    ),
    "a text part that declares base64, 8-bit bytes": lambda size: base64_text_message(
        size, b"ab\xe9\r\n"
    ),
    "a file of base64 whose lines are of five widths": lambda size: base64_file_message(size),
    "a file of base64 with a blank between the groups": lambda size: base64_file_message(
        size, spaced=True
    ),
    "a file of base64 whose last group is cut": lambda size: base64_file_message(size, cut=3),
    "a file of base64 on one line": lambda size: base64_file_message(size, one_line=True),
    "a uuencoded text part": uuencoded_text_message,
    "480 text parts of 17 KiB": many_parts_message,
    "a multipart that declares base64, a preamble that looks like base64": lambda size: (
        declared_multipart_message(size, edge="preamble")
    ),
    "a multipart that declares base64, an epilogue that looks like base64": lambda size: (
        declared_multipart_message(size, edge="epilogue")
    ),
    "a forwarded multipart with a preamble and an epilogue": forwarded_multipart_message,
}


async def _smtp_send_new_memory(world: World, make: Callable[[], bytes]) -> None:
    """``_smtp_send`` to the MSA of a message that arrives as new memory, as the bytes aiosmtpd
    collects do: made here and held by the envelope alone, which the handler lets go of when it
    hands the message over (``_smtp_send`` is given the test's own bytes, and its frame holds them
    for as long as the send lasts)."""
    handler = MsaHandler(world.factory, read_factory=world.read_factory)
    envelope = Envelope()
    envelope.mail_from = ALICE
    envelope.rcpt_tos = [BOB, CAROL]
    envelope.content = make()
    reply = await handler.handle_DATA(None, _smtp_session(auth=ALICE), envelope)  # ty: ignore[invalid-argument-type]
    assert reply == "250 Message accepted for delivery", reply


async def make_text_file_send(
    rig: Rig, path: str, shape: str = "file", *, fresh: bool = False, bcc: bool = False
) -> Send:
    """A message of 8 MiB with a text file attached (lines of three characters) through ``path`` (a
    warm-up of 300 KiB first): the inbound message of port 25, the MSA, EAS SendMail or EWS
    CreateItem. The file is an attachment: its bytes are stored as an attachment row, where the
    body of a message is a column of the item's row. ``shape`` ``"part"`` makes the message ONE text
    part instead, whose text is the body: a TEXT parameter of the INSERT of the item's row.
    ``fresh``: the MSA's message is made a new copy inside the count, as the bytes aiosmtpd
    collects are; the handler is handed the test's own bytes otherwise, which are not memory the
    count sees (the other paths make their message in the count: the stamped copy, the request's
    slice, the decoded MimeContent). ``bcc``: with a Bcc header, which the wire message loses."""
    sender = SENDER if path == "inbound" else ALICE

    def message(size: int, seed: int) -> bytes:
        return text_message(size, sender=sender, seed=seed, shape=shape, bcc=DAN if bcc else None)

    warm, raw = message(300 * KIB, 9), message(rig.mib * MIB, 2)
    client = rig.client
    if path == "inbound":
        await _inbound_send(rig.world, warm, (BOB,))
        return Send(lambda: _inbound_send(rig.world, raw, (BOB,)), len(raw))
    if path == "smtp_587":
        await _smtp_send(rig.world, "587", warm)
        if fresh:
            return Send(
                lambda: _smtp_send_new_memory(rig.world, lambda: bytes(bytearray(raw))), len(raw)
            )
        return Send(lambda: _smtp_send(rig.world, "587", raw), len(raw))
    assert client is not None
    if path == "eas_sendmail":
        await _eas_post(client, *_compose_request("SendMail", warm, rig.next_id()))
        url, body = _compose_request("SendMail", raw, rig.next_id())
        return Send(lambda: _eas_post(client, url, body), len(raw))
    await _ews_post(client, _create_item(warm, "SendOnly"))
    request = _create_item(raw, "SendOnly")
    return Send(lambda: _ews_post(client, request), len(raw))


# --------------------------------------------------------------------------- #
# A client's MIME with LF line ends
# --------------------------------------------------------------------------- #


async def make_lf_client_send(rig: Rig, path: str) -> Send:
    """A message of 8 MiB of photos, with a Bcc header and the LF line ends that a client other than
    Apple's writes, through EAS SendMail or EWS CreateItem (``path`` ``eas_sendmail``,
    ``ews_sendonly`` or ``ews_sendandsave``; a warm-up of 300 KiB first). The wire message is that
    MIME made CRLF with the Bcc header gone, a message of its own that the client's reading cannot
    be shared with: two messages are read, and the request holds the first (the Mime of the tree, or
    the decoded MimeContent) while the second is made and read."""
    client = rig.client
    assert client is not None

    def message(size: int, seed: int) -> bytes:
        return photos_message(size, bcc=DAN, seed=seed).replace(b"\r\n", b"\n")

    warm, raw = message(300 * KIB, 9), message(rig.mib * MIB, 2)
    if path == "eas_sendmail":
        await _eas_post(client, *_compose_request("SendMail", warm, rig.next_id()))
        url, body = _compose_request("SendMail", raw, rig.next_id())
        return Send(lambda: _eas_post(client, url, body), len(raw))
    disposition = "SendOnly" if path == "ews_sendonly" else "SendAndSaveCopy"
    await _ews_post(client, _create_item(warm, disposition))
    request = _create_item(raw, disposition)
    return Send(lambda: _ews_post(client, request), len(raw))


#: path -> (its maker, the whole-message parses it makes), for the paths the ``PATHS`` of the
#: one-reading test lacks. A parse counts from 256 KiB: the reply that a ReplyToItem or the web's
#: reply sends is a few hundred bytes (``UNREAD`` says why those paths read no message that large).
EXTRA_PATHS: dict[str, tuple[Maker, int]] = {
    # the delivery's one reading; the reply is composed from a template, far below the size of a
    # parse that counts
    "rule_reply": (make_rule_reply, 1),
    "ews_reply_sendonly": (lambda rig: make_ews_response(rig, "ReplyToItem", "SendOnly"), 0),
    "ews_reply_saved": (lambda rig: make_ews_response(rig, "ReplyToItem", "SendAndSaveCopy"), 0),
    "ews_forward_sendonly": (lambda rig: make_ews_response(rig, "ForwardItem", "SendOnly"), 0),
    "ews_forward_saved": (lambda rig: make_ews_response(rig, "ForwardItem", "SendAndSaveCopy"), 1),
    "ews_update_sendonly": (lambda rig: make_ews_update_send(rig, "SendOnly"), 1),
    "ews_update_saved": (lambda rig: make_ews_update_send(rig, "SendAndSaveCopy"), 1),
    "web_reply": (lambda rig: make_web_answer(rig, False), 0),
    "web_forward": (lambda rig: make_web_answer(rig, True), 1),
    # a draft stored with LF line ends that the send does not edit: the stored MIME is
    # read for the decision, and the wire message, made CRLF, is read again
    "ews_senditem_lf": (lambda rig: make_ews_lf_senditem(rig, save=True), 2),
    "ews_senditem_lf_sendonly": (lambda rig: make_ews_lf_senditem(rig, save=False), 2),
    "ews_update_flag_lf_sendonly": (lambda rig: make_ews_lf_update_send(rig, "SendOnly"), 2),
    "ews_update_flag_lf_saved": (lambda rig: make_ews_lf_update_send(rig, "SendAndSaveCopy"), 2),
    # a text file of 8 MiB attached: one reading, whose text part is a run of lines
    "inbound_text_file": (lambda rig: make_text_file_send(rig, "inbound"), 1),
    "smtp_587_text_file": (lambda rig: make_text_file_send(rig, "smtp_587"), 1),
    "eas_sendmail_text_file": (lambda rig: make_text_file_send(rig, "eas_sendmail"), 1),
    "ews_sendonly_text_file": (lambda rig: make_text_file_send(rig, "ews_sendonly"), 1),
    # a client's MIME with LF line ends: the client's message is read, and the wire
    # message made CRLF from it is read again
    "eas_sendmail_lf": (lambda rig: make_lf_client_send(rig, "eas_sendmail"), 2),
    "ews_sendonly_lf": (lambda rig: make_lf_client_send(rig, "ews_sendonly"), 2),
    "ews_sendandsave_lf": (lambda rig: make_lf_client_send(rig, "ews_sendandsave"), 2),
}

#: The paths of ``EXTRA_PATHS`` that are requests to EAS or EWS: a world is built by the name of the
#: path, and the rig serves both only for the names its ``HTTP_PATHS`` lists, so these are built
#: as its ``ews_sendonly`` is.
HTTP_EXTRA = frozenset(
    {
        "ews_reply_sendonly",
        "ews_reply_saved",
        "ews_forward_sendonly",
        "ews_forward_saved",
        "ews_update_sendonly",
        "ews_update_saved",
        "ews_senditem_lf",
        "ews_senditem_lf_sendonly",
        "ews_update_flag_lf_sendonly",
        "ews_update_flag_lf_saved",
        "eas_sendmail_text_file",
        "ews_sendonly_text_file",
        "eas_sendmail_lf",
        "ews_sendonly_lf",
        "ews_sendandsave_lf",
    }
)


@pytest_asyncio.fixture
async def rig_for(
    rig_for_2_07: Callable[[str, int], Awaitable[Rig]],  # noqa: F811
) -> AsyncIterator[Callable[[str, int], Awaitable[Rig]]]:
    """``await rig_for(path, mib)``: the one-reading test's, for every path of this file."""

    async def build(path: str, mib: int) -> Rig:
        return await rig_for_2_07("ews_sendonly" if path in HTTP_EXTRA else path, mib)

    yield build


#: Every path the peak gate watches: the one-reading test's, and the one it had no entry for.
GATED: dict[str, Maker] = {
    **{path: maker for path, (maker, _) in PATHS.items()},
    **{path: maker for path, (maker, _) in EXTRA_PATHS.items()},
}


@pytest.mark.parametrize("mib", SIZES)
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_rules_reply_reads_its_message_once(
    mib: int, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """The delivery reads the message once (the structure check, the envelope, the iMIP probes and
    the copy are all that one reading), and the reply a rule sends from a template is no whole
    message: one parse of the large message, at 1 MiB and at 8 MiB. The reply is really queued to
    the sender, so what is counted is a delivery that fired the rule."""
    maker, expected = EXTRA_PATHS["rule_reply"]
    rig = await rig_for("rule_reply", mib)
    send = await maker(rig)
    probe, _ = await counted("rule_reply", mib, send.run)
    probe.assert_whole_parses(expected)
    assert queued_recipients(rig.world) == [[SENDER], [SENDER]], "the warm-up's and the send's"


# --------------------------------------------------------------------------- #
# The peak of every path: what Python and SQLite hold AT ONCE, phase by phase
# --------------------------------------------------------------------------- #

TABLE = os.environ.get("PYX_GATES_TABLE")


def largest_stored_message(world: World) -> int:
    """The length of the largest message the world holds: the message the send made (its copies and
    the outbound row are that message's bytes, give or take a header).

    It is what the memory is measured against, not what a maker says it built: the web's draft of
    "8 MiB of photos" is 6 MiB of files and a message of 8.2 MiB (the maker says 10.7), and a
    SmartForward's merged message is 2.6 % longer than its photos as base64 make it (the lines are
    broken)."""
    with session_scope(world.factory) as session:
        stored = session.scalar(select(func.max(Item.mime_blob.size_sql()))) or 0
        queued = session.scalar(select(func.max(OutboundMessage.mime_blob.size_sql()))) or 0
    return max(stored, queued)


@dataclass(frozen=True)
class Phase:
    """One stretch of a send between two cuts. ``began`` is what began it (the statement, a commit,
    a rollback); ``python`` and ``sqlite`` are the highest levels the two counters stood at in it,
    levels and not growth."""

    began: str
    python: int
    sqlite: int


class Phases:
    """The cuts of a send: a phase ends and the next begins at every SQL statement the engines
    execute and at every commit and rollback. ``phases`` is the list of them once it ends.

    Python's peak (``tracemalloc``) is read and reset at a cut. The reset sets the peak to the level
    now, so the next phase begins at the level the last one left: a memory held across the cut is in
    the peak of both. SQLite's is a window of ``write_lock_probe`` for each phase. A new window
    resets the process's high-water mark and hands the mark that ended to every window still open,
    so the next window is made BEFORE the one that ends is closed (it gets the peak of its own
    phase, and the probe around the whole send gets it too: that probe reads what it would read
    without the cuts, which :class:`Measured` keeps for the check).

    Everything between two cuts is in a phase, whatever it is (a statement, a blob read with
    SQLite's incremental I/O, Python's own work), so the phases cover the send without a gap. A cut
    takes a lock and reads two counters; the engines' threads wait for each other there for
    microseconds. Where a thread allocates while another cuts, the allocation is in the phase it
    falls in: a peak that rose and fell again inside the microseconds of the cut is the one thing a
    cut can lose, and it is not a memory anything held."""

    def __init__(self, engines: Sequence[Engine]) -> None:
        self.phases: list[Phase] = []
        self._engines = tuple(engines)
        self._guard = threading.Lock()
        self._counters = _sqlite_counters()
        self._window: _SqliteWindow | None = None
        self._began = "the start of the send"
        # (kept: ``event.remove`` takes the very object ``event.listen`` was given)
        self._listeners: list[tuple[Engine, str, Callable[..., None]]] = []

    def __enter__(self) -> Phases:
        tracemalloc.reset_peak()
        if self._counters is not None:
            self._window = _SqliteWindow(self._counters)
        for engine in self._engines:
            for name, listener in (
                ("before_cursor_execute", self._statement),
                ("commit", self._commit),
                ("rollback", self._rollback),
            ):
                event.listen(engine, name, listener)
                self._listeners.append((engine, name, listener))
        return self

    def __exit__(self, *exc: object) -> None:
        for engine, name, listener in self._listeners:
            event.remove(engine, name, listener)
        self._cut(None)

    def _statement(self, conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ANN001
        self._cut(" ".join(statement.split())[:80])

    def _commit(self, conn) -> None:  # noqa: ANN001
        self._cut("COMMIT")

    def _rollback(self, conn) -> None:  # noqa: ANN001
        self._cut("ROLLBACK")

    def _cut(self, began: str | None) -> None:
        """End the phase that is on and, unless this is the end of the send, begin ``began``."""
        with self._guard:
            current, peak = tracemalloc.get_traced_memory()
            tracemalloc.reset_peak()
            ended, self._window = self._window, None
            if began is not None and self._counters is not None:
                self._window = _SqliteWindow(self._counters)
            sqlite = 0
            if ended is not None:
                ended.close()
                sqlite = ended.reading().peak
            self.phases.append(Phase(self._began, max(peak, current), sqlite))
            if began is not None:
                self._began = began


@dataclass(frozen=True)
class Measured:
    """What a send held above what it held before it began, in bytes."""

    #: Python's memory at its peak and SQLite's at its own, over the whole send. Their sum is the
    #: most the two could have come to if they had peaked together (the earlier stand-in counts
    #: Python alone).
    python: int
    sqlite: int
    #: The most the two held AT ONCE: the largest over the phases of Python's peak in the phase plus
    #: SQLite's, each above its level when the send began. Never more than ``python + sqlite``.
    at_once: int
    #: The phase that sets it: what began it, and its two parts.
    began: str
    phase_python: int
    phase_sqlite: int
    #: SQLite's peak as the lock probe around the whole send reads it. ``sqlite`` is derived from
    #: the phases, and is the same number: the cuts lose nothing.
    probe_sqlite: int
    #: The large whole-message parses the send made.
    parses: int
    #: How many phases the send was cut into.
    phases: int


async def measure(run: Callable[[], Awaitable[None]], engines: Sequence[Engine]) -> Measured:
    """``run()`` with Python's allocations and SQLite's memory counted, phase by phase, from just
    before it starts. What was built before (the request) is not in the count; what the clients in
    the process allocate while it runs is. Python's levels are read against what ``tracemalloc``
    held when the count began, SQLite's against the probe's start."""
    sqlite_memory_available()  # (the counters are looked for once: before the count, not in it)
    gc.collect()
    tracemalloc.start(1)
    try:
        with lock_probe() as probe:
            python_base = tracemalloc.get_traced_memory()[0]
            began = probe.sqlite_memory()
            sqlite_base = began.start if began is not None else 0
            with Phases(engines) as cuts:
                await run()
    finally:
        tracemalloc.stop()
    ended = probe.sqlite_memory()
    above = [
        (phase.began, max(0, phase.python - python_base), max(0, phase.sqlite - sqlite_base))
        for phase in cuts.phases
    ]
    where, phase_python, phase_sqlite = max(above, key=lambda a: a[1] + a[2])
    return Measured(
        python=max(a[1] for a in above),
        sqlite=max(a[2] for a in above),
        at_once=phase_python + phase_sqlite,
        began=where,
        phase_python=phase_python,
        phase_sqlite=phase_sqlite,
        probe_sqlite=ended.growth if ended is not None else 0,
        parses=len(probe.whole_parses()),
        phases=len(above),
    )


@dataclass(frozen=True)
class Peak:
    """A send's :class:`Measured` against its message."""

    measured: Measured
    #: The message the memory is measured against (:func:`largest_stored_message`).
    message: int
    #: What the maker declared the message to be (``Send.message``), for the table.
    declared: int

    @property
    def multiple(self) -> float:
        """What the gate judges: what the send held AT ONCE, in multiples of the message."""
        return self.measured.at_once / self.message

    @property
    def sum_multiple(self) -> float:
        """Each part at its own peak, in multiples of the message."""
        return (self.measured.python + self.measured.sqlite) / self.message

    def describe(self) -> str:
        m = self.measured
        sqlite = (
            f"{m.phase_sqlite / MIB:.1f} MiB of SQLite's"
            if sqlite_memory_available()
            else "SQLite's memory not counted: it cannot be read here"
        )
        return (
            f"{self.multiple:.2f} x the message at once ({m.phase_python / MIB:.1f} MiB traced + "
            f"{sqlite} in the phase that began with {m.began!r}, for a message of "
            f"{self.message / MIB:.1f} MiB); each at its own peak {self.sum_multiple:.2f} x "
            f"({m.python / MIB:.1f} MiB + {m.sqlite / MIB:.1f} MiB)"
        )


async def peak_of_send(send: Send, world: World) -> Peak:
    """``send.run()`` measured (:func:`measure`) over the world's two engines, against the message
    it stored."""
    measured = await measure(send.run, [world.engine, world.read_engine])
    return Peak(measured, largest_stored_message(world), send.message)


def record(path: str, peak: Peak) -> None:
    if TABLE:
        m = peak.measured
        row = {
            "path": path,
            "message": peak.message,
            "declared": peak.declared,
            "python": m.python,
            "sqlite": m.sqlite,
            "at_once": m.at_once,
            "multiple": round(peak.multiple, 4),
            "sum_multiple": round(peak.sum_multiple, 4),
            "began": m.began,
            "phase_python": m.phase_python,
            "phase_sqlite": m.phase_sqlite,
            "probe_sqlite": m.probe_sqlite,
            "parses": m.parses,
            "phases": m.phases,
        }
        with open(TABLE, "a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")


def record_text(name: str, seen: Measured, message: int) -> None:
    """The peak of a text gate (``TEXT_READINGS``: the reading or the structure check alone,
    Python's memory only) in the table."""
    if TABLE:
        row = {
            "path": name,
            "message": message,
            "python": seen.python,
            "at_once": seen.at_once,
            "multiple": round(seen.at_once / message, 4),
        }
        with open(TABLE, "a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")


@pytest.mark.parametrize("path", list(GATED))
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_send_peaks_at_three_times_its_message_or_less(
    path: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """Spec section 5: one send holds at most 3 x the message (about 185 MiB for 45 MiB of photos)
    at its peak, Python's memory and SQLite's together at once. At 8 MiB of photos, with
    the request built before the count starts. What a path held on the code before the memory
    work (the copy map, Python alone, 12 MiB of photos): 12.2 to 15.9 x."""
    rig = await rig_for(path, PHOTOS_MIB)
    send = await GATED[path](rig)
    peak = await peak_of_send(send, rig.world)
    record(path, peak)
    assert peak.measured.sqlite == peak.measured.probe_sqlite, "the cuts lost SQLite's peak"
    assert peak.multiple <= TARGET, f"{path}: {peak.describe()}; the target is {TARGET} x"


@pytest.mark.parametrize("shape", list(TEXT_READINGS))
async def test_a_large_text_part_is_read_at_three_times_its_message_less_a_margin(
    shape: str,
) -> None:
    """``MessageReading.of`` of a message of 8 MiB that is one text part (what is read at the end
    of SMTP's DATA, and by every send): at most 2.85 x the message (3 x less 5 %), where it held
    14.9 x for lines of three characters, 11.1 x beyond Latin-1 and 5.7 x for lines of 76 in a
    multipart (the table of the LF drafts). The reading alone, Python's memory in every thread,
    as the gates count a send. (Fails on 172ca2f.) The next shapes, which 6bfbeea read at: a
    forwarded message 13.9 x, a body of CRLFs 26.6 x, a multipart preamble 11.8 x, a second
    Content-Type 11.8 x (the door's check read the message again), one line 6.3 x, a part that
    is no text 11.8 x. The shapes after those, which c924128 read at: base64 declared over lines of
    three characters 12.8 x, words 8.5 x, 8-bit bytes 28.4 x; a file of base64 of five widths
    3.7 x, with blanks between the groups 4.4 x, the last group cut 5.4 x, all on one line
    3.0 x; a uuencoded text 7.0 x; 480 text parts 2.9 x; a multipart that declares base64 2.0 x;
    a forwarded multipart with a preamble and an epilogue 2.6 x. (Fails on c924128 for the nine
    of them that were over the margin.)"""
    raw = TEXT_READINGS[shape](PHOTOS_MIB * MIB)

    async def read() -> None:
        reading = await asyncio.to_thread(MessageReading.of, raw, limits=DEFAULT_LIMITS)
        assert reading.parsed.body_text

    seen = await measure(read, [])
    record_text(f"reading: {shape}", seen, len(raw))
    multiple = seen.at_once / len(raw)
    assert multiple <= TEXT_MARGIN, (
        f"{shape}: {multiple:.2f} x the message ({seen.python / MIB:.1f} MiB of Python for a "
        f"message of {len(raw) / MIB:.1f} MiB); the target is {TARGET} x less a margin"
    )


#: The shapes whose structure the check of a door counts (``HeaderLimits.check``, which reads the
#: message with compat32): a multipart with a large text part, the shapes of the next set that have
#: entities to count.
CHECKED_TEXTS = (
    "a multipart with a large part, lines of 76",
    "a forwarded message whose text is large, lines of three characters",
    "a multipart whose root has a second Content-Type",
    "a multipart preamble, lines of three characters",
    "a part that is no text, lines of three characters",
    "a file of base64 whose lines are of five widths",
    "480 text parts of 17 KiB",
    "a multipart that declares base64, a preamble that looks like base64",
    "a forwarded multipart with a preamble and an epilogue",
)


@pytest.mark.parametrize("shape", CHECKED_TEXTS)
async def test_a_large_text_is_checked_at_three_times_its_message_less_a_margin(
    shape: str,
) -> None:
    """``HeaderLimits.check`` of a message of 8 MiB (the EAS Type 4 draft Add, the retry that is
    answered 118, ``refuse_oversize_headers``, a message whose header words were defanged): at most
    2.85 x the message. It counted the entities with the standard library's parser, which kept
    every line of every part as a line object: 11.8 x a multipart with 8 MiB of text (from a
    review). Python's memory in every thread, as the reading's gate counts it.
    (Fails on 6bfbeea.)"""
    raw = TEXT_READINGS[shape](PHOTOS_MIB * MIB)

    async def check() -> None:
        await asyncio.to_thread(DEFAULT_LIMITS.check, raw)

    seen = await measure(check, [])
    record_text(f"check: {shape}", seen, len(raw))
    multiple = seen.at_once / len(raw)
    assert multiple <= TEXT_MARGIN, (
        f"{shape}: {multiple:.2f} x the message ({seen.python / MIB:.1f} MiB of Python for a "
        f"message of {len(raw) / MIB:.1f} MiB); the target is {TARGET} x less a margin"
    )


#: A message that is ONE text part of 8 MiB, by the world it is sent in (``rig_for``'s name) and its
#: maker. Not in ``EXTRA_PATHS``: it misses the target, by the INSERT of its ``body`` column (see
#: the module docstring), so it has no gate; ``test_a_text_body_costs_python_twice_its_message...``
#: pins what Python holds there. Every path makes its message as new memory in the count.
TEXT_BODY_PATHS: dict[str, tuple[str, Maker]] = {
    "inbound": ("inbound_1", lambda rig: make_text_file_send(rig, "inbound", "part")),
    "smtp_587": ("smtp_587", lambda rig: make_text_file_send(rig, "smtp_587", "part", fresh=True)),
    "eas_sendmail": (
        "ews_sendonly",
        lambda rig: make_text_file_send(rig, "eas_sendmail", "part"),
    ),
    "ews_sendonly": (
        "ews_sendonly",
        lambda rig: make_text_file_send(rig, "ews_sendonly", "part"),
    ),
    # (with a Bcc header the wire message is another message than the client's, which the commit
    # lets go of before the statement)
    "smtp_587_bcc": (
        "smtp_587",
        lambda rig: make_text_file_send(rig, "smtp_587", "part", fresh=True, bcc=True),
    ),
    "eas_sendmail_bcc": (
        "ews_sendonly",
        lambda rig: make_text_file_send(rig, "eas_sendmail", "part", bcc=True),
    ),
    "ews_sendonly_bcc": (
        "ews_sendonly",
        lambda rig: make_text_file_send(rig, "ews_sendonly", "part", bcc=True),
    ),
}

#: What Python holds at the INSERT of the item, in multiples of the message: the message that is
#: stored, and its text. A copy more than that is 3 x, and 5 x with SQLite's.
TEXT_BODY_PYTHON = 2.15


@pytest.mark.parametrize("path", list(TEXT_BODY_PATHS))
@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")  # the test client's
async def test_a_text_body_costs_python_twice_its_message_at_its_insert(
    path: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """A message of 8 MiB that is one text part, through port 25, the MSA, EAS SendMail and EWS
    CreateItem: its text is bound as a TEXT parameter of the INSERT of the item's row, where SQLite
    holds it twice. Python holds the message that is stored (the commit writes it into the row's
    blob right after the statement) and the text, 2.0 x, on every path; with SQLite's 2.0 x that is
    4.0 x, over the target, and no transport can lift it: the copy each of them holds beside the
    text IS the stored message (a search for one to let go before the statement found none, and the
    MSA's 3.0 x was the harness's own: ``fresh``). This holds Python's part to it, so that no
    transport adds a copy of the message to the statement: also with a Bcc header, where the wire
    message is another message than the client's and the client's is let go of before the commit
    (it stood beside the other, 3.05 x, before that)."""
    world_name, maker = TEXT_BODY_PATHS[path]
    rig = await rig_for(world_name, PHOTOS_MIB)
    send = await maker(rig)
    peak = await peak_of_send(send, rig.world)
    m = peak.measured
    assert m.began.startswith("INSERT INTO item"), peak.describe()
    assert m.phase_python <= TEXT_BODY_PYTHON * peak.message, f"{path}: {peak.describe()}"


# --------------------------------------------------------------------------- #
# The measure itself: the cuts must not hide a coincidence, nor invent one
# --------------------------------------------------------------------------- #

#: The row SQLite rebuilds, and what a fake send holds in Python while it does.
BLOB = 4 * MIB
HELD = 6 * MIB
LEEWAY = MIB // 2


def rebuild(engine: Engine) -> None:
    """One UPDATE of the row: SQLite reads its record and builds it again, twice the blob in its
    memory for the length of the statement, that nothing in Python holds (the update that marks a
    forwarded message does it to a whole message)."""
    with engine.begin() as connection:
        connection.execute(text("UPDATE t SET n = n + 1"))


@pytest.fixture
def row_database(tmp_path: Path) -> Iterator[Engine]:
    """A database of its own with one row that holds ``BLOB`` bytes, and its page cache warm."""
    if not sqlite_memory_available():
        pytest.skip("SQLite's memory cannot be read here")
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'phases.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, n INTEGER, b BLOB)"))
        connection.execute(text("INSERT INTO t (n, b) VALUES (0, :b)"), {"b": bytes(BLOB)})
    rebuild(engine)
    yield engine
    engine.dispose()


async def rebuilt_alone(engine: Engine) -> int:
    """What SQLite allocates for one ``rebuild``, with Python holding nothing."""

    async def alone() -> None:
        rebuild(engine)

    seen = await measure(alone, [engine])
    assert seen.sqlite >= BLOB, "SQLite builds the record again: at least the blob"
    return seen.sqlite


async def test_what_python_holds_while_sqlite_rebuilds_a_row_is_added_to_it(
    row_database: Engine,
) -> None:
    """A fake send that holds ``HELD`` bytes in Python while its statement makes SQLite allocate
    ``rebuilt`` reads ``HELD + rebuilt``: the phase of the statement begins at the level Python
    stood at."""
    rebuilt = await rebuilt_alone(row_database)

    async def holding() -> None:
        held = bytearray(HELD)
        rebuild(row_database)
        del held

    seen = await measure(holding, [row_database])

    assert abs(seen.at_once - (HELD + rebuilt)) < LEEWAY, (seen, rebuilt)
    assert seen.began.startswith("UPDATE")
    assert seen.phases >= 3, "BEGIN IMMEDIATE, the UPDATE and the commit are cuts"


async def test_a_hold_made_in_an_earlier_phase_is_still_added_in_the_phase_of_the_statement(
    row_database: Engine,
) -> None:
    """The cuts must not split a coincidence: Python's memory is made after one statement began
    and is held through the next transaction's UPDATE, three cuts later."""
    rebuilt = await rebuilt_alone(row_database)

    async def earlier() -> None:
        with row_database.begin() as connection:
            connection.execute(text("SELECT count(*) FROM t"))
            held = bytearray(HELD)  # (in the phase of the SELECT)
        rebuild(row_database)  # (BEGIN IMMEDIATE, the UPDATE and the commit are later phases)
        del held

    seen = await measure(earlier, [row_database])

    assert abs(seen.at_once - (HELD + rebuilt)) < LEEWAY, (seen, rebuilt)
    assert seen.began.startswith("UPDATE")


@pytest.mark.parametrize("statement_first", [False, True], ids=["hold first", "statement first"])
async def test_a_hold_and_a_statement_that_do_not_overlap_are_not_added(
    row_database: Engine, statement_first: bool
) -> None:
    """Nor does it invent a coincidence: Python's memory is let go of before the statement (or made
    after it), so the two never came together. Each at its own peak they still add up to
    ``HELD + rebuilt``; the figure the phases give is the larger of the two, in either order (a
    high-water mark that was not started again at every cut would carry the earlier one into the
    later phases)."""
    rebuilt = await rebuilt_alone(row_database)

    async def apart() -> None:
        if statement_first:
            rebuild(row_database)
        held = bytearray(HELD)
        del held
        if not statement_first:
            rebuild(row_database)

    seen = await measure(apart, [row_database])

    assert abs(seen.python + seen.sqlite - (HELD + rebuilt)) < LEEWAY, (seen, rebuilt)
    assert abs(seen.at_once - max(HELD, rebuilt)) < LEEWAY, (seen, rebuilt)
    assert seen.at_once < HELD + rebuilt - LEEWAY


async def test_the_phases_see_the_sqlite_peak_the_probe_sees(row_database: Engine) -> None:
    """SQLite's high-water mark is the process's, and every cut starts it again: the peak derived
    from the phases is the one the probe around the whole send reads, over many statements."""

    async def many() -> None:
        for _ in range(3):
            rebuild(row_database)
            with row_database.begin() as connection:
                connection.execute(text("SELECT count(*) FROM t"))

    seen = await measure(many, [row_database])

    assert seen.phases >= 12
    assert seen.sqlite == seen.probe_sqlite
    assert seen.sqlite >= BLOB


# --------------------------------------------------------------------------- #
# The gates are of every path, and of the counts they were given
# --------------------------------------------------------------------------- #

#: The copy map's send paths (``COPYMAP-stage2.md`` section 4), by the names ``PATHS`` gives them.
SEND_PATHS = (
    "eas_sendmail",
    "eas_smartreply",
    "eas_smartforward",
    "ews_sendonly",
    "ews_sendandsave",
    "ews_mac_pair",
    "ews_senditem",
    "web_send",
    "smtp_587",
    "smtp_25",
    "inbound_1",
    "inbound_2",
    "inbound_calendar",
    "inbound_winmail",
    "rule_forward_remote",
    "rule_forward_attachment",
    "rule_redirect",
    "rule_reply",
    # (and the sends outside the copy map brought to the target later)
    "ews_reply_sendonly",
    "ews_reply_saved",
    "ews_forward_sendonly",
    "ews_forward_saved",
    "ews_update_sendonly",
    "ews_update_saved",
    "web_reply",
    "web_forward",
    # (and the drafts stored with LF line ends brought to it later)
    "ews_senditem_lf",
    "ews_senditem_lf_sendonly",
    "ews_update_flag_lf_sendonly",
    "ews_update_flag_lf_saved",
    # (and the text file of 8 MiB brought to it later)
    "inbound_text_file",
    "smtp_587_text_file",
    "eas_sendmail_text_file",
    "ews_sendonly_text_file",
    # (and the client's LF MIME brought to it later)
    "eas_sendmail_lf",
    "ews_sendonly_lf",
    "ews_sendandsave_lf",
)

#: The paths that read two messages, and why: every other path reads one, but for the ones in
#: ``UNREAD``. (The count is of whole-message parses of at least 256 KiB; the header block is read
#: as often as it is wanted.)
TWO_READS = {
    "ews_mac_pair": "two requests, two messages: the send, and the copy filed into Sent Items",
    "ews_senditem_edited": "the stored MIME is read to tell that it moved on, and then the message "
    "composed from the draft's rows",
    "web_send_edited": "the same, from the web",
    "rule_forward_local": "the delivery's message, and the forward: a new message, which the local "
    "recipient's copy is stored from",
    "rule_forward_attachment": "the delivery's message, and the original that the builder parses "
    "to nest it",
    # (ews_forward_saved was here until a fix: the forward was read to file its Sent copy, and
    # read again for the blind recipients the copy keeps, when _keep_blind_recipients parsed the
    # whole message for its headers. They are the copy's reading's now: one reading.)
    # the draft is stored with LF line ends and the send edits nothing in it: the stored
    # MIME is read once, to tell that it still says what the rows say (and as the header check),
    # and the wire message, which is that MIME with its line ends made CRLF, is another message:
    # the first reading cannot be shared with it (its body is not the same bytes), so it is read
    # again, with the first reading and the stored MIME let go of before
    "ews_senditem_lf": "the stored LF MIME is read for the decision, and the CRLF wire message "
    "made of it is read again (its body is not the same bytes)",
    "ews_senditem_lf_sendonly": "the same, with no Sent copy asked for: Bob is a local recipient, "
    "so the wire message is read in advance",
    "ews_update_flag_lf_sendonly": "the same, through UpdateItem's sending disposition",
    "ews_update_flag_lf_saved": "the same, with the Sent copy",
    # a client that writes LF line ends: its message is read (the header check, the
    # decision to send), and the wire message, which is that message with its line ends made CRLF
    # and its Bcc header gone, is another message that the first reading cannot be shared with
    "eas_sendmail_lf": "the client's LF message, and the CRLF wire message made of it (its body is "
    "not the same bytes)",
    "ews_sendonly_lf": "the same, for the MimeContent of a CreateItem",
    "ews_sendandsave_lf": "the same, with the Sent copy",
}

#: The paths that read no message of 256 KiB or more, and why. A count of none is pinned like the
#: others: a path that begins to read a large message fails here and in the parse test.
UNREAD = {
    "ews_reply_sendonly": "a reply is a few hundred bytes (the new text, the quoted body, the "
    "threading headers); the message it answers, 8 MiB, is not read: only the References of its "
    "header block, which is read from the database a piece at a time",
    "ews_reply_saved": "the same, and the Sent copy of the reply is as small",
    "ews_forward_sendonly": "a forward is composed from the original's rows, its files read one at "
    "a time from the database, and sent as it is composed: nothing reads it back, the Sent copy "
    "that would is not asked for",
    "web_reply": "the same as the EWS reply: the draft is a few hundred bytes, the original is "
    "only marked answered",
}


def test_every_send_path_is_gated() -> None:
    """A path that leaves ``PATHS`` (or is renamed there) leaves the gates with it: this fails
    instead, so that a target is not undone by the list that holds it."""
    assert [path for path in SEND_PATHS if path not in GATED] == []
    assert [path for path in EXTRA_PATHS if path in PATHS] == [], "it has an entry in PATHS now"


def test_a_path_reads_its_message_once_unless_it_sends_two() -> None:
    """The counts the paths are pinned at (in the one-reading test's ``PATHS`` and in
    ``EXTRA_PATHS``) are one, and two where a send is two messages, with the reason in
    ``TWO_READS``; or none, where the only message of a size to read is not read at all, with the
    reason in ``UNREAD``. A count raised to make a failing test pass fails here."""
    pinned = {path: count for path, (_, count) in {**PATHS, **EXTRA_PATHS}.items()}
    assert pinned == {
        path: 2 if path in TWO_READS else 0 if path in UNREAD else 1 for path in pinned
    }
    assert [path for path in TWO_READS if path not in pinned] == []
    assert [path for path in UNREAD if path not in pinned] == []
    assert not set(TWO_READS) & set(UNREAD)
