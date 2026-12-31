"""Mail: composing, drafts and sending.

The web's OWN version of the EWS draft and send sequence: a draft is made like EWS
CreateItem ``SaveOnly`` makes one (a composed RFC 5322 message delivered into Drafts, the blind
recipients as rows, the threading headers as stored properties), kept current like EWS UpdateItem
keeps one (the rows change, ``compose.refresh_mime`` rewrites the MIME), and sent like EWS SendItem
sends one (``tests/web/mail/test_drafts_parity.py`` holds each step to it).

WRITE TABLE (what the compose endpoints store, and what stores the same):

=========================  =========================================  ===========================
What                       Stored as                                  Same as
=========================  =========================================  ===========================
new draft                  ``deliver(raw, folder_role=DRAFTS)``: ORIG  EWS CreateItem ``SaveOnly``
                           / TO / CC rows from the composed headers,
                           HTML body, preview; Bcc rows; the
                           ``MSG_REFERENCES`` / ``MSG_IN_REPLY_TO``
                           properties
draft edit                 subject / body / recipient rows, the        EWS UpdateItem on a draft
                           threading properties, then the draft's
                           MIME composed again from the rows
                           (``compose.refresh_mime``); one change
                           number bump
attachment add / remove    ``add_attachment`` / ``remove_attachment``  EWS CreateAttachment /
                           and ``compose.refresh_mime``                DeleteAttachment
forward attachments        the source's rows copied into the draft     the Mac's Forward
                           (as far as the attachment total allows)
send                       compose_from_store (the draft as it is      EWS SendItem
                           now), header limits, the send-identity
                           gate, the envelope (rows + headers),
                           ``commit_submission``, the Sent copy (Bcc
                           rows kept), the draft deleted
reply / forward mark       ``replystate.record_verb`` on the original  the Mac's reply marking
=========================  =========================================  ===========================

THE THREE PHASES. Composing a
draft's MIME from its rows and preparing a message to send are whole-message work, 0.25 to 0.6 s per
MiB, and a write transaction that did it held the database's one write lock for all of it. So a
save and a Send are each three steps, which the routes (``compose_routes``) run one after the other
on ``DbWork``, and which :func:`save_draft` and :func:`send_draft` still run in line on a session
for any direct caller:

* READ (``dbwork.read``: the read-only engine, closed before anything is computed): the answers the
  rows alone give (a draft that is gone or was sent, a stale change number, nothing to save), and
  otherwise the draft as a plain :class:`outgoing.DraftSnapshot` -- :func:`read_save`,
  :func:`read_send`;
* COMPUTE (``dbwork.compute``: no session at all): the draft's MIME composed from the snapshot with
  the page's changes applied, or the message prepared to send (the bytes, the identity gate, the
  envelope, the wire copy and its reading) -- :func:`plan_save`, :func:`prepare_web_send`;
* WRITE (``dbwork.write``: the short transaction): the checks again, with the same cheap reads, and
  then the rows that were prepared -- :func:`write_save`, :func:`commit_web_send`. A draft that
  moved in between (its change number, the caller's addresses) is composed or prepared again inside
  the transaction, which is what every save and Send did before, and says so in the log;
* SETTLE, for a Send only (``dbwork.settle``: no session held, its own short transactions): the
  rule sends the commit's local delivery recorded (a recipient's forward or reply)
  are composed once the write has returned -- :func:`compose_recorded_sends`.

An upload of a file to a draft and the removal of one are the same three steps. Each rewrote
the draft's whole MIME from every file inside its write transaction
(``compose.refresh_mime``: every file read and base64-encoded again), and each upload
recomposes the files uploaded before it, so the lock was held for a time that grows with the
square of the number of photos. :func:`read_upload` and :func:`read_removal` answer what the
rows alone answer and else read the draft; :func:`plan_upload` and :func:`plan_removal`
compose its new MIME with no session (the new file added exactly as the write will store it, or
the removed one gone), after taking a large-message slot;
:func:`add_file` and :func:`remove_file`, given the plan, store the row and the planned MIME in
a short transaction. Given no plan (a direct caller, or a draft that moved since the plan was
made) they compose inside their transaction, as they always did.

Differences from EWS, each on purpose:

* the send identity gate is the EAS / SMTP one, ``sendidentity.gate_send_identity`` (it REWRITES
  a From the user may not use to their primary address, like EAS and the SMTP submission port)
  where EWS REJECTS with ErrorSendAsDenied -- the web only offers the user's own addresses, so it
  is a safety net;
* the wire message gets a ``multipart/alternative`` (plain text first, then the HTML) where the
  stored draft, and EWS's send, are the single HTML part ``compose_from_store`` writes; the plain
  text is :func:`content.textconv.html_to_text` of the same HTML. Message-ID is
  ``<web.COMPOSE_ID@domain>`` (see below);
* the Sent copy goes to the acting mailbox: the web never sends on behalf of another mailbox.

IDEMPOTENCE. The page makes a ``compose_id``. The message's Message-ID is derived
from it (``<web.COMPOSE_ID@PRIMARY-DOMAIN>``, stamped on the draft when the web makes it and on the
message when it is sent or held for later). A draft that is there was not sent: the transaction that
sends it deletes it. When it is not there, a Send repeated with the same ``compose_id`` finds the
Sent copy (or the message that waits in the Outbox) by Message-ID (an indexed column) and answers
"already sent" instead of mailing twice, and an autosave that arrives after the send finds it too
and does not re-create the draft. Either is told when the message that went says something else
than what it brings (:attr:`Became.earlier`). A Message-ID that another message has is not given to
a second one (:func:`message_id_for`). No new table.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import logging
import re
import secrets
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
from email.message import EmailMessage, Message, MIMEPart
from email.utils import getaddresses
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from .... import itemactions, outgoing
from ....compose import (
    MSG_IN_REPLY_TO,
    MSG_REFERENCES,
    TRACE_HEADERS,
    attach_to_draft,
    body_preview,
    detach_from_draft,
    header_safe,
    is_mail_note,
    message_references,
    protection,
    refresh_mime,
    stored_head,
)
from ....config import Config
from ....content.conversation import message_id_tokens
from ....content.headeredit import CRLF, edit_headers
from ....content.headerguard import (
    DEFAULT_LIMITS,
    DEFAULT_POLICY,
    SMTP_POLICY,
    HeaderLimits,
    RunsError,
    Skeleton,
    SkeletonMessage,
    parse_bytes,
    parse_headers,
    parse_skeleton,
)
from ....content.mime import (
    ParsedMessage,
    fit_addresses,
    format_address,
    header_section,
    part_text,
    readable_address,
    straighten_headers,
)
from ....content.reading import MessageReading
from ....content.textconv import html_to_text, text_to_html
from ....delivery import PreparedDelivery, deliver, file_sent_copy, prepare_delivery, store_delivery
from ....mailaddr import fold_address
from ....outgoing import (
    DraftAttachment,
    DraftProperty,
    DraftRecipient,
    DraftSnapshot,
    Finalized,
)
from ....pendingsend import PendingSend, compose_sends, note_pending_sends, take_pending_sends
from ....replystate import FORWARD, REPLY_TO_ALL, REPLY_TO_SENDER, record_verb
from ....scheduledsend import deferred_time_of
from ....sendidentity import (
    CallerIdentity,
    aligned_envelope_sender,
    gate_send_identity,
    read_caller_identity,
    read_identity_headers,
)
from ....smtp.submission import (
    LargeMessageSlot,
    PreparedSubmission,
    commit_submission,
    date_of_sending,
    large_message_slot,
    missing_date,
    prepare_submission,
)
from ....store import (
    Attachment,
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    User,
    UserAddress,
    add_attachment,
    allocate_change_numbers,
    delete_item,
    touch_item,
)
from ....store import properties as store_properties
from ....store.blobio import blob_connection, is_large, lean_page_cache
from ....store.blobstore import Blob, Mime, as_stored
from ....store.search import gal_users
from ...core.dates import long_date
from ...core.textinput import parse_uint, strip_xml_illegal
from . import model
from .model import AttachmentInfo, MailPrefs, base_type, clean_name, content_id_of
from .sanitize import clean_html

logger = logging.getLogger(__name__)

#: The most attachment bytes one message carries: 35 MiB, seven 5 MB photos, which is what the Mac
#: can send. It was 25 MiB, what mail providers accept (the server has no
#: outbound size setting) and a bound on what composing the MIME of a draft cost in memory (about
#: 7 times the attachments) while that was done under the write lock; a later change made it
#: cheap. A full draft is a message of 47.9 MiB on the wire (base64 and its line ends), a hundred
#: kilobytes under the 48 MiB the SMTP submission ports take.
MAX_ATTACHMENTS_BYTES = 35 * 1024 * 1024
COMPOSE_ID = re.compile(r"[0-9a-f]{16,64}\Z")
#: The property that remembers what a draft answers: ``"<verb>:<mid of the original>"``.
SOURCE_KEY = "web:reply_source"
#: The Message-ID of that original, which it keeps when it is archived, moved or trashed. (Each of
#: them gives it a new ``mid``.)
SOURCE_ID_KEY = "web:reply_source_id"
MAX_BODY_CHARS = 2_000_000
MAX_RECIPIENTS = 200
#: What a save or send may post as recipients, before any of it is parsed: the number of
#: values (the page sends one per chip) and their total length (200 recipients with long names are
#: well under it). ``email.utils.getaddresses`` costs ~1.3 ms per KB, so this bounds the work.
MAX_RECIPIENT_VALUES = 2 * MAX_RECIPIENTS
MAX_RECIPIENT_CHARS = 40_000
SUBJECT_MAX = 500
#: What the panel says of a draft that another program signed or encrypted.
SIGNED_NOTICE = (
    "This message was signed on another device. If you change it here, the signature is removed."
)
SEALED_NOTICE = "This message is encrypted. You can send it as it is, but not change it here."
_SIGNATURE_TYPES = frozenset(
    {
        "application/pkcs7-signature",
        "application/x-pkcs7-signature",
        "application/pgp-signature",
    }
)
#: The files of which a signed or encrypted message has one at least, by their type (RFC 8551
#: section 3, RFC 3156 sections 4 and 5).
_PROTECTING_TYPES = _SIGNATURE_TYPES | {
    "application/pkcs7-mime",
    "application/x-pkcs7-mime",
    "application/pgp-encrypted",
}
#: An address: no whitespace, brackets, quotes or control characters (a control character in an
#: address would be stored, mailed and written into the Mac's XML).
_ADDRESS = re.compile(
    r"[^@\s<>,;\"()\[\]\\\x00-\x1f\x7f]+@[^@\s<>,;\"()\[\]\\\x00-\x1f\x7f]+\."
    r"[^@\s<>,;\"()\[\]\\\x00-\x1f\x7f]{2,}\Z"
)
_VERBS = {"reply": REPLY_TO_SENDER, "replyall": REPLY_TO_ALL, "forward": FORWARD}
_NAME_MAX = 200


def new_compose_id() -> str:
    return secrets.token_hex(16)


# --------------------------------------------------------------------------------------------
# People
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Person:
    name: str
    address: str

    @property
    def formatted(self) -> str:
        """The person in a header field: a name beyond ASCII is encoded, one with a comma quoted."""
        return format_address(header_safe(self.name), self.address) if self.name else self.address

    @property
    def text(self) -> str:
        """The person as people read it, in the text of a mail and on the page."""
        return readable_address(header_safe(self.name), self.address)


@dataclass(frozen=True, slots=True)
class Identity:
    """An address the user may send from (the primary one and every alias)."""

    address: str
    name: str
    primary: bool

    @property
    def formatted(self) -> str:
        return Person(self.name, self.address).formatted

    @property
    def text(self) -> str:
        return Person(self.name, self.address).text


def identities(session: Session, user_id: int) -> tuple[Identity, ...]:
    user = session.get(User, user_id)
    assert user is not None
    # A user made without a display name carries their address as one: that is not a name.
    name = user.display_name if user.display_name and "@" not in user.display_name else ""
    found = [Identity(user.primary_address, name, True)]
    for address in session.scalars(
        select(UserAddress.address).where(UserAddress.user_id == user_id).order_by(UserAddress.id)
    ):
        if address.lower() != user.primary_address.lower():
            found.append(Identity(address, name, False))
    return tuple(found)


def valid_address(address: str) -> bool:
    return bool(_ADDRESS.match(address)) and len(address) <= 320


#: ``Name <a@b>`` with a name that is not quoted: the form the compose panel posts.
_NAME_ANGLE = re.compile(r"^\s*(.*?)\s*<([^<>]*)>\s*$", re.DOTALL)


def _split_entries(value: str) -> list[str]:
    """``value`` cut at the commas and semicolons outside quotes and angle brackets."""
    entries: list[str] = []
    current: list[str] = []
    quoted = angle = False
    for ch in value:
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch == "<":
            angle = True
        elif not quoted and ch == ">":
            angle = False
        if not quoted and not angle and ch in ",;":
            entries.append("".join(current))
            current = []
        else:
            current.append(ch)
    entries.append("".join(current))
    return entries


def _addresses_of(value: str) -> list[tuple[str, str]]:
    """``(name, address)`` pairs of one recipient field value.

    The strict parser answers ``('', '')`` for the whole value when one unquoted display name holds
    an ``@``, a ``[...]`` or an unbalanced parenthesis (``Carl Doe [EXT] <carl@example.net>``), and
    that name is what the compose panel posts, unquoted. Such a value is read entry by entry, the
    ``Name <address>`` form first, so nobody named that way is dropped."""
    found = getaddresses([value])
    if all(name.strip() or address.strip() for name, address in found):
        return found
    pairs: list[tuple[str, str]] = []
    for entry in _split_entries(value):
        match = _NAME_ANGLE.match(entry)
        if match is not None:
            pairs.append((match.group(1).strip().strip('"').strip(), match.group(2).strip()))
        else:
            pairs.extend(getaddresses([entry]))
    return pairs


#: What has a meaning of its own in a list of addresses or in a header, or is no text.
_LIST_SYNTAX = re.compile(r"(?:[\s<>,;:\"()\[\]\\\x00-\x1f\x7f]|=\?)+")


def _read_entries(value: str) -> list[tuple[str, str]]:
    """``value`` as ``(name, address)`` pairs. Where it holds anything that is no address it is read
    entry by entry, and such an entry is kept as it was typed: the parser makes "Ben" of
    "Ben Moor", and nothing of "ben@"."""
    found = _addresses_of(value)
    if all(valid_address(address.strip()) for _name, address in found):
        return found
    pairs: list[tuple[str, str]] = []
    for entry in _split_entries(value):
        read = _addresses_of(entry)
        named = _NAME_ANGLE.match(entry)
        if len(read) == 1 and valid_address(read[0][1].strip()):
            pairs += read
        elif named is not None:
            pairs.append((named.group(1).strip('" '), named.group(2)))
        else:
            pairs.append(("", entry))
    return pairs


def _words(text: str) -> str:
    """An entry that is no address yet as a draft keeps it: its words, without what would break a
    list of addresses. The phone gets the draft's To as such a list, and so does whoever reads its
    MIME. (A blank in place of what goes, so that no other address comes of it.)"""
    return strip_xml_illegal(" ".join(_LIST_SYNTAX.split(text)))[:320].strip()


def parse_people(
    values: Iterable[str], *, limit: int | None = None, unfinished: bool = False
) -> tuple[list[Person], list[str]]:
    """``Name <a@b>`` or ``a@b`` entries (each may hold several, comma separated) as people, and
    the entries that are not addresses (so a send can refuse them). Repeats collapse.

    ``unfinished`` keeps those entries among the people too, each in its place, as a draft does: a
    name that was typed and is no address yet is not lost with a save.

    With ``limit`` it stops once more than ``limit`` people and invalid entries are found (the
    caller refuses a list that long), so a huge list costs no more than a long one. It parses
    whatever it is given: a request handler bounds the size first (:data:`MAX_RECIPIENT_CHARS`)
    and runs this off the event loop."""
    people: list[Person] = []
    invalid: list[str] = []
    seen: set[object] = set()
    for value in values:
        for name, address in _read_entries(value):
            address = address.strip()
            if not address and not name.strip():
                continue
            person = Person(header_safe(strip_xml_illegal(name))[:_NAME_MAX], address)
            key: object = address.casefold()
            if not valid_address(address):
                invalid.append((name or address).strip() or value.strip())
                words = _words(address)
                person = key = Person(person.name, words) if words else Person("", _words(name))
                if not unfinished or not person.address:
                    continue
            if key not in seen:
                seen.add(key)
                people.append(person)
            if limit is not None and len(people) + (0 if unfinished else len(invalid)) > limit:
                return people, invalid
    return people, invalid


def _unseen(people: Iterable[Person], *taken: Iterable[Person]) -> tuple[Person, ...]:
    """``people`` once each, without anyone already in ``taken``."""
    seen = {p.address.casefold() for group in taken for p in group}
    found: list[Person] = []
    for person in people:
        if person.address.casefold() not in seen:
            seen.add(person.address.casefold())
            found.append(person)
    return tuple(found)


# --------------------------------------------------------------------------------------------
# What the compose panel starts from
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ComposeSeed:
    compose_id: str
    #: The draft this panel edits (``None`` until it is first saved) and its change number.
    mid: int | None
    change_number: int | None
    sender: str
    identities: tuple[Identity, ...]
    to: tuple[Person, ...]
    cc: tuple[Person, ...]
    bcc: tuple[Person, ...]
    subject: str
    #: The body as HTML for the editor (cleaned by the compose policy).
    body: str
    attachments: tuple[AttachmentInfo, ...]
    in_reply_to: str = ""
    references: str = ""
    #: ``"102:<mid>"`` when this answers a message ("" otherwise), and that message's Message-ID.
    source: str = ""
    source_id: str = ""
    #: A forward's original: its files are offered, and copied into the draft on its first save.
    forward_from: int | None = None
    forward_files: tuple[AttachmentInfo, ...] = ()
    title: str = "New Message"
    size_cap: int = 0
    #: What the user has to know of a signed or encrypted draft, and whether it can be changed.
    notice: str = ""
    locked: bool = False


def _signature_html(prefs: MailPrefs) -> str:
    if not (prefs.signature_on and prefs.signature.strip()):
        return ""
    lines = html_lib.escape(prefs.signature.strip()).replace("\r\n", "\n").replace("\n", "<br>")
    return f'<div class="signature">-- <br>{lines}</div>'


def _empty_line() -> str:
    return "<div><br></div>"


def _clean_original(body: str | None, body_type: int | None) -> str:
    if not body:
        return ""
    if body_type == 2:
        return clean_html(body, allow_remote=False, compose=True).html
    return text_to_html(body, document=False)


def _prefix(subject: str, *words: str) -> str:
    stripped = subject.strip()
    lowered = stripped.lower()
    if any(lowered.startswith(word) for word in words):
        return stripped
    return f"{words[0].title()} {stripped}".strip()


def _person_line(person: Person) -> str:
    return html_lib.escape(person.text)


def _address_list(people: Sequence[Person]) -> str:
    return html_lib.escape(", ".join(p.text for p in people))


def _original(session: Session, mailbox_id: int, mid: int, message_id: str = "") -> Item | None:
    """The message a draft answers or forwards: by its ``mid``, or by its ``message_id`` when it was
    archived, moved or trashed since, which gave it another ``mid``. Of several copies it is the one
    that was moved last. (What lies in Drafts under that id may say something else by now.)"""
    mail = (
        Item.mailbox_id == mailbox_id,
        Item.is_associated.is_(False),
        itemactions.mail_class_clause(),
    )
    found = session.scalar(select(Item).where(*mail, Item.mid == mid))
    if found is not None or not message_id:
        return found
    unsent = (SpecialFolder.DRAFTS.value, SpecialFolder.OUTBOX.value)
    return session.scalar(
        select(Item)
        .join(Folder, Folder.id == Item.folder_id)
        .where(
            *mail,
            Item.internet_message_id == message_id,
            or_(Folder.special_role.is_(None), Folder.special_role.not_in(unsent)),
        )
        .order_by(Item.mid.desc())
        .limit(1)
    )


def _people_of(item: Item, kind: RecipientType, *, unfinished: bool = False) -> tuple[Person, ...]:
    """The people of ``item``; with ``unfinished`` also the entries of a draft that are no address
    yet, from here or from the phone."""
    return tuple(
        Person(r.display_name or "", r.email_address)
        for r in item.recipients
        if r.recipient_type == kind and (unfinished or valid_address(r.email_address))
    )


def new_compose(
    session: Session,
    mailbox_id: int,
    user_id: int,
    *,
    zone: ZoneInfo,
    clock: str,
    to: Sequence[str] = (),
    reply: int | None = None,
    replyall: int | None = None,
    forward: int | None = None,
    draft: int | None = None,
    size_cap: int = 0,
) -> ComposeSeed | None:
    """The state a compose panel opens with; ``None`` when the message it names is not in this
    mailbox. Exactly one of ``reply``, ``replyall``, ``forward``, ``draft`` (a message id), or
    ``to`` (prefilled recipients), or none of them (a blank message)."""
    ids = identities(session, user_id)
    prefs = model.mail_prefs(session, user_id)
    signature = _signature_html(prefs)
    if draft is not None:
        return _open_draft(session, mailbox_id, draft, ids, size_cap)
    chosen = reply or replyall or forward
    if chosen is None:
        people, _bad = parse_people(to)
        return ComposeSeed(
            new_compose_id(),
            None,
            None,
            ids[0].address,
            ids,
            tuple(people),
            (),
            (),
            "",
            _empty_line() + signature,
            (),
            size_cap=size_cap,
        )
    original = _original(session, mailbox_id, chosen)
    detail = model.message_detail(session, mailbox_id, user_id, chosen)
    if original is None or detail is None:  # (any mail the reader shows: an invitation as well)
        return None
    verb = _VERBS["forward" if forward else "replyall" if replyall else "reply"]
    senders = _people_of(original, RecipientType.ORIG)
    reply_to = _people_of(original, RecipientType.REPLY_TO)
    originals_to = _people_of(original, RecipientType.TO)
    originals_cc = _people_of(original, RecipientType.CC)
    own = {i.address.casefold(): i.address for i in ids}
    folder = session.get(Folder, original.folder_id)
    outgoing = folder is not None and folder.special_role in (
        SpecialFolder.SENT.value,
        SpecialFolder.DRAFTS.value,
    )
    # One's own mail is told by its sender: it may lie anywhere by now. But a form on a web page
    # writes in the owner's name too, and says in Reply-To who filled it in (who may have a copy).
    known = {p.address.casefold() for p in originals_to} | own.keys()
    mine = [p for p in senders if p.address.casefold() in own]
    if mine and all(p.address.casefold() in known for p in reply_to):
        outgoing = True
    # From the address it went from, or came to.
    found = [*(mine if outgoing else ()), *originals_to, *originals_cc]
    sender = next(
        (own[p.address.casefold()] for p in found if p.address.casefold() in own), ids[0].address
    )
    when = long_date(original.date_received or original.created_at, zone, clock=clock)
    who = senders[0] if senders else Person("", "")
    tokens = message_id_tokens(original.internet_message_id or "")
    message_id = tokens[-1] if tokens else ""
    quoted = _clean_original(original.body, original.native_body_type)
    source, source_id = f"{verb}:{original.mid}", original.internet_message_id or ""
    if forward:
        header = (
            "<div>Begin forwarded message:</div><div><br></div>"
            f"<div><b>From:</b> {_person_line(who)}</div>"
            f"<div><b>Subject:</b> {html_lib.escape(original.subject or '')}</div>"
            f"<div><b>Date:</b> {html_lib.escape(when)}</div>"
            f"<div><b>To:</b> {_address_list(originals_to)}</div>"
            + (f"<div><b>Cc:</b> {_address_list(originals_cc)}</div>" if originals_cc else "")
        )
        body = (
            _empty_line()
            + signature
            + f'<div><br></div><blockquote type="cite">{header}<div><br></div>{quoted}</blockquote>'
        )
        return ComposeSeed(
            new_compose_id(),
            None,
            None,
            sender,
            ids,
            (),
            (),
            (),
            _prefix(original.subject or "", "fwd:", "fw:"),
            body,
            (),
            source=source,
            source_id=source_id,
            forward_from=original.mid,
            forward_files=_as_listed(detail.attachments),
            title="Forward",
            size_cap=size_cap,
        )
    target = originals_to if outgoing else (reply_to or senders)
    to_people = _unseen([p for p in target if p.address.casefold() not in own] or target)
    cc_people: tuple[Person, ...] = ()
    if replyall:
        others = [p for p in (*originals_to, *originals_cc) if p.address.casefold() not in own]
        cc_people = _unseen(others, to_people)
    references = " ".join([*message_id_tokens(message_references(original) or ""), *tokens][-20:])
    body = _empty_line() + signature
    if prefs.include_original and quoted:
        attribution = html_lib.escape(f"On {when}, ") + _person_line(who) + " wrote:"
        body += (
            f'<div><br></div><div>{attribution}</div><blockquote type="cite">{quoted}</blockquote>'
        )
    return ComposeSeed(
        new_compose_id(),
        None,
        None,
        sender,
        ids,
        to_people,
        cc_people,
        (),
        _prefix(original.subject or "", "re:"),
        body,
        (),
        in_reply_to=message_id,
        references=references,
        source=source,
        source_id=source_id,
        title="Reply All" if replyall else "Reply",
        size_cap=size_cap,
    )


def _open_draft(
    session: Session, mailbox_id: int, mid: int, ids: tuple[Identity, ...], size_cap: int
) -> ComposeSeed | None:
    item = find_draft(session, mailbox_id, mid)
    if item is None:
        return None
    sender = next(
        (r.email_address for r in item.recipients if r.recipient_type == RecipientType.ORIG), ""
    )
    chosen = next((i for i in ids if i.address.casefold() == sender.casefold()), ids[0])
    guarded = _protection(item)
    message_id = item.internet_message_id or ""
    compose_id = _compose_id_of(message_id)
    if not compose_id or _is_taken(session, message_id, item):
        compose_id = new_compose_id()
    source = _stored(item, SOURCE_KEY) or ""
    headers_reply = _in_reply_to(item)
    to, cc, bcc = (
        _people_of(item, kind, unfinished=True)
        for kind in (RecipientType.TO, RecipientType.CC, RecipientType.BCC)
    )
    return ComposeSeed(
        compose_id, item.mid, item.change_number, chosen.address, ids,
        to, cc, bcc, item.subject or "", _for_the_editor(item), _attachment_infos(item),
        in_reply_to=headers_reply, references=message_references(item) or "", source=source,
        source_id=_source_id(session, item), title=item.subject or "New Message", size_cap=size_cap,
        notice={"signed": SIGNED_NOTICE, "sealed": SEALED_NOTICE}.get(guarded, ""),
        locked=guarded == "sealed",
    )  # fmt: skip


def _for_the_editor(item: Item) -> str:
    """The text of a stored message as the editor is given it."""
    body = item.body or ""
    if item.native_body_type != 2:
        return text_to_html(body, document=False)
    return clean_html(body, allow_remote=False, compose=True).html


def _answered(session: Session, item: Item) -> tuple[int | None, Item | None]:
    """What the draft ``item`` is (102 a reply, 103 to all, 104 a forward) and the message it
    answers. A reply that was begun before the server kept the Message-ID of that message names it
    in its In-Reply-To."""
    verb, _, mid = (_stored(item, SOURCE_KEY) or "").partition(":")
    number = parse_uint(mid)
    if number is None:
        return None, None
    message_id = _stored(item, SOURCE_ID_KEY) or _stored(item, MSG_IN_REPLY_TO) or ""
    return parse_uint(verb), _original(session, item.mailbox_id, number, message_id)


def _source_id(session: Session, item: Item) -> str:
    """The Message-ID of the message the draft ``item`` answers, for the page to give back."""
    known = _stored(item, SOURCE_ID_KEY)
    if known is not None:
        return known
    _verb, original = _answered(session, item)
    return (original.internet_message_id or "") if original is not None else ""


def _in_reply_to(item: Item) -> str:
    stored = _stored(item, MSG_IN_REPLY_TO)
    if stored is not None:
        return stored
    if item.mime_blob is None:
        return ""
    return str(parse_headers(item.mime_blob).get("In-Reply-To") or "")


# --------------------------------------------------------------------------------------------
# Suggestions
# --------------------------------------------------------------------------------------------


def suggest(session: Session, mailbox_id: int, needle: str, limit: int = 8) -> list[Person]:
    """People whose name or address contains ``needle``: the user's contacts first (their three
    e-mail slots and their names), then the server's directory (``store.search.gal_users``)."""
    text = needle.strip()
    if len(text) < 1:
        return []
    like = f"%{text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')}%"
    slots = tuple(f"eas:Contacts:Email{n}Address" for n in (1, 2, 3))
    name_keys = ("eas:Contacts:FirstName", "eas:Contacts:LastName", "eas:Contacts:FileAs")
    matching = (
        select(ItemProperty.item_id)
        .join(Item, Item.id == ItemProperty.item_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.message_class.like("IPM.Contact%"),
            ItemProperty.prop_key.in_((*slots, *name_keys)),
            ItemProperty.value_text.like(like, escape="\\"),
        )
        .distinct()
        .limit(limit * 3)
    )
    found: list[Person] = []
    seen: set[str] = set()
    for item_id in session.scalars(matching):
        props = {
            p.prop_key: (p.value_text or "")
            for p in session.scalars(select(ItemProperty).where(ItemProperty.item_id == item_id))
        }
        name = props.get("eas:Contacts:FileAs") or " ".join(
            part
            for part in (props.get("eas:Contacts:FirstName"), props.get("eas:Contacts:LastName"))
            if part
        )
        for slot in slots:
            address = props.get(slot, "").strip()
            if valid_address(address) and address.casefold() not in seen:
                seen.add(address.casefold())
                found.append(Person(name.strip(), address))
    for user in gal_users(session, text.casefold()):
        if user.primary_address.casefold() not in seen:
            seen.add(user.primary_address.casefold())
            found.append(Person(user.display_name or "", user.primary_address))
    ranked = sorted(
        found,
        key=lambda p: (
            not (
                p.address.casefold().startswith(text.casefold())
                or p.name.casefold().startswith(text.casefold())
            ),
        ),
    )
    return ranked[:limit]


# --------------------------------------------------------------------------------------------
# Drafts
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DraftData:
    """What the compose page posts on every save and on Send."""

    compose_id: str
    sender: str
    #: The people, and what was typed for one and is no address yet (:func:`parse_people`): a draft
    #: keeps it as the phone's drafts do, and a Send is refused for it.
    to: tuple[Person, ...]
    cc: tuple[Person, ...]
    bcc: tuple[Person, ...]
    subject: str
    #: The editor's HTML, already cleaned by the compose policy.
    body: str
    in_reply_to: str = ""
    references: str = ""
    source: str = ""
    #: The Message-ID of the message in ``source`` (``None``: the page does not say, because it was
    #: open before the server was updated; what the draft has of it stays).
    source_id: str | None = None
    forward_from: int | None = None
    forward_keep: tuple[int, ...] = ()
    #: The page says that nothing in the panel was changed since it was given the draft with the
    #: change number it posts: the draft stays, and goes out, as it is stored.
    unchanged: bool = False
    #: The page says that the panel was changed since a Send or Send later whose answer was lost:
    #: what went with it, if it did, is an earlier version.
    newer: bool = False
    #: Whether the page knows what it is to be told that its message waits for its time. (One that
    #: was open before the server was updated does not: to it that draft is gone.)
    knows_held: bool = False
    #: The user cancels the message that waits: it is a draft again before it is saved.
    unhold: bool = False
    #: Send later: the time the user chose, as the form posted it (``datetime-local`` text in
    #: their zone); only the schedule route reads it.
    when: str = ""

    @property
    def recipients(self) -> tuple[Person, ...]:
        return (*self.to, *self.cc, *self.bcc)

    @property
    def unfinished(self) -> bool:
        """Whether it names anybody who has no address yet."""
        return not all(valid_address(p.address) for p in self.recipients)

    @property
    def forward_id(self) -> str:
        """The Message-ID of the message whose files are taken along ("" when it is not known)."""
        known = self.source.partition(":")[2] == str(self.forward_from)
        return (self.source_id or "") if known else ""


@dataclass(frozen=True, slots=True)
class Became:
    """What a draft became that is not in Drafts any more: the copy in Sent, or the message that
    waits in the Outbox for its time (``due``)."""

    mid: int
    change_number: int
    due: datetime | None
    attachments: tuple[AttachmentInfo, ...]
    #: It says something else than the page holds now: it is an earlier version of that.
    earlier: bool = False


@dataclass(frozen=True, slots=True)
class DraftOutcome:
    #: ``ok`` saved or unchanged; ``conflict`` the draft changed elsewhere (``change_number`` is
    #: the current one); ``gone`` it was deleted elsewhere; ``sent`` this compose was already
    #: sent and ``held`` it waits for its time (``became`` is that message); ``invalid`` the
    #: message cannot be saved/sent (``error`` says why).
    status: str
    mid: int | None = None
    change_number: int | None = None
    error: str = ""
    attachments: tuple[AttachmentInfo, ...] = ()
    #: Something the user should read although the draft was saved (a forward that could not take
    #: all of the original's files along).
    note: str = ""
    #: The files of the original, by number, for want of which a forward was not sent.
    left_out: tuple[int, ...] = ()
    #: When a forward's first save has made the draft: the number each of its ``attachments`` has in
    #: the original.
    forwarded: tuple[int, ...] = ()
    became: Became | None = field(default=None, compare=False)


def clean_body(markup: str) -> str:
    """The editor's HTML through the compose policy, as a minimal HTML document."""
    cleaned = clean_html(markup[:MAX_BODY_CHARS], allow_remote=False, compose=True).html
    return f"<html><body>{cleaned}</body></html>"


def primary_domain(session: Session, mailbox_id: int) -> str:
    mailbox = session.get(Mailbox, mailbox_id)
    assert mailbox is not None
    address = mailbox.owner.primary_address
    return address.split("@", 1)[1] if "@" in address else "localhost"


def web_message_id(compose_id: str, domain: str) -> str:
    return f"<web.{compose_id}@{domain}>"


def _compose_id_of(message_id: str) -> str:
    match = re.fullmatch(r"<web\.([0-9a-f]{16,64})@[^>]+>", message_id.strip())
    return match.group(1) if match else ""


def find_draft(session: Session, mailbox_id: int, mid: int) -> Item | None:
    return session.scalar(
        select(Item)
        .join(Folder, Folder.id == Item.folder_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.mid == mid,
            Folder.special_role == SpecialFolder.DRAFTS.value,
            Item.is_associated.is_(False),
        )
    )


def _by_message_id(
    session: Session, mailbox_id: int, message_id: str, role: SpecialFolder
) -> Item | None:
    return session.scalar(
        select(Item)
        .join(Folder, Folder.id == Item.folder_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.internet_message_id == message_id,
            Folder.special_role == role.value,
        )
    )


def _identity_for(ids: Sequence[Identity], address: str) -> Identity:
    return next((i for i in ids if i.address.casefold() == address.casefold()), ids[0])


def _row_records(data: DraftData, identity: Identity) -> tuple[DraftRecipient, ...]:
    """The recipient rows ``data`` says a draft has, as plain values: the originator, then the To,
    Cc and Bcc people. What the compute step puts in the draft it composes, and what
    :func:`_rows` makes the stored rows of."""
    records = [
        DraftRecipient(int(RecipientType.ORIG), identity.address, header_safe(identity.name))
    ]
    for kind, people in (
        (RecipientType.TO, data.to),
        (RecipientType.CC, data.cc),
        (RecipientType.BCC, data.bcc),
    ):
        records += [DraftRecipient(int(kind), p.address, header_safe(p.name)) for p in people]
    return tuple(records)


def _rows(data: DraftData, identity: Identity) -> list[Recipient]:
    return [
        Recipient(
            recipient_type=RecipientType(r.recipient_type),
            email_address=r.email_address,
            display_name=r.display_name,
        )
        for r in _row_records(data, identity)
    ]


def _replace_rows(item: Item, rows: Iterable[Recipient]) -> None:
    """Give a draft the originator, To, Cc and Bcc ``rows``; of the others it keeps Reply-To."""
    for row in list(item.recipients):
        if row.recipient_type in _EDITED_KINDS:
            item.recipients.remove(row)
    item.recipients.extend(rows)


def _signature_of(rows: Iterable[Recipient | DraftRecipient]) -> list[tuple[int, str, str]]:
    return [
        (int(r.recipient_type), r.email_address.casefold(), r.display_name or "")
        for r in rows
        if r.recipient_type in _EDITED_KINDS
    ]


def _raw_draft(identity: Identity, data: DraftData, message_id: str) -> bytes:
    composed = EmailMessage(policy=DEFAULT_POLICY)
    composed["From"] = identity.formatted
    if data.to:
        composed["To"] = ", ".join(p.formatted for p in data.to)
    if data.cc:
        composed["Cc"] = ", ".join(p.formatted for p in data.cc)
    if data.subject:
        composed["Subject"] = header_safe(data.subject)
    composed["Message-ID"] = message_id
    fit_addresses(composed)
    references = message_id_tokens(data.references)
    if references:
        composed["References"] = " ".join(references)
    replied = message_id_tokens(data.in_reply_to)
    if replied:
        composed["In-Reply-To"] = replied[-1]
    composed.set_content(data.body, subtype="html")
    return composed.as_bytes()


def _threading_values(data: DraftData) -> dict[str, str | None]:
    """The stated threading headers, as EWS CreateItem stores them (a value that is empty is not
    stored -- ``None`` -- and the composed MIME says the same)."""
    values = {
        MSG_REFERENCES: data.references.strip() or None,
        MSG_IN_REPLY_TO: data.in_reply_to.strip() or None,
        SOURCE_KEY: data.source or None,
    }
    if data.source_id is not None:
        values[SOURCE_ID_KEY] = data.source_id or None
    return values


def _threading(item: Item, data: DraftData) -> None:
    store_properties.apply_property_changes(item, _threading_values(data))


def _threaded(properties: Iterable[DraftProperty], data: DraftData) -> tuple[DraftProperty, ...]:
    """``properties`` as :func:`_threading` leaves a draft's property rows: the stated keys set
    where they are (a new one at the end) or removed, the others as they were."""
    rows = list(properties)
    for key, value in _threading_values(data).items():
        index = next((n for n, row in enumerate(rows) if row.prop_key == key), None)
        if value is None:
            if index is not None:
                del rows[index]
        elif index is None:
            rows.append(DraftProperty(key, value))
        else:
            rows[index] = DraftProperty(key, value)
    return tuple(rows)


def _attachment_infos(item: Item) -> tuple[AttachmentInfo, ...]:
    """The files of a draft as the panel lists them. The signature of a signed message is none."""
    signed = any(_is_signature(a) for a in item.attachments) and _protection(item) == "signed"
    return _as_listed(
        AttachmentInfo(a.attach_number, a.name, a.content_type, a.size, a.content_id, a.is_inline)
        for a in sorted(item.attachments, key=lambda a: a.attach_number)
        if not (signed and _is_signature(a))
    )


def _as_listed(files: Iterable[AttachmentInfo]) -> tuple[AttachmentInfo, ...]:
    """``files`` as the panel lists them: every file of the message, also a picture that stands in
    its text. The editor shows no pictures, so nothing else on the page would tell of it, and in
    what is written here it is a file like any other (:func:`_as_file`)."""
    return tuple(replace(f, name=clean_name(_file_label(f.name, f.content_type))) for f in files)


def _file_label(name: str, content_type: str) -> str:
    """The name a file goes under. A picture in a text often has none, and the reader of its mail
    called it "attachment", which no computer knows how to open."""
    kind, _, subtype = base_type(content_type).partition("/")
    if name not in ("", "attachment") or kind != "image":
        return name
    extension = subtype.partition("+")[0]  # (jpeg, png, svg: what a file name ends with)
    return f"picture.{extension}" if extension.isalnum() else "picture"


def _file_type(content_type: str, original: Item | None) -> str:
    """The type a file of the message ``original`` goes under in a forward. The report in a bounce
    is text, and as what it is called there it cannot be written into a mail as a file. The calendar
    file of an invitation is a file: as a calendar part it would invite whoever gets the forward."""
    kind = base_type(content_type)
    if kind == "message/delivery-status":
        return "text/plain"
    invites = kind == "text/calendar" and original is not None and not is_mail_note(original)
    return "application/ics" if invites else content_type


def _as_file(row: DraftAttachment) -> DraftAttachment:
    """``row`` in a draft whose text was written here. No picture stands in that, so one that did
    is an ordinary file of the message now."""
    row = replace(row, name=_file_label(row.name, row.content_type))
    if not row.is_inline:
        return row
    return replace(row, content_id=None, content_location=None, is_inline=False)


#: What shows a file of the message in its text (Apple Mail has an ``<object>`` for a PDF), and the
#: Content-ID of that file in it.
_FRAME = re.compile(
    r"""<(?:img|object)\b(?:[^>"']|"[^"]*"|'[^']*')*+>(?:\s*</object>)?""", re.IGNORECASE
)
_SHOWN = re.compile(r"""\s(?:src|data)\s*=\s*["']?\s*cid:([^"'\s>]*)""", re.IGNORECASE)


def _without_picture(item: Item | DraftSnapshot, number: int) -> str | None:
    """The text of the draft ``item`` when the file ``number`` is taken off it. A picture leaves
    nothing where it stood: whoever got the mail would see an empty frame there. (The page shows no
    pictures in a text, and its text is not changed by this: it is not saved for it.)"""
    files = (a for a in item.attachments if a.attach_number == number)
    name = content_id_of(next((a.content_id for a in files), None))
    if not name or item.native_body_type != 2:
        return item.body

    def left(frame: re.Match[str]) -> str:
        shown = _SHOWN.search(frame[0])
        address = unquote(html_lib.unescape(shown[1])) if shown is not None else ""
        return "" if content_id_of(address) == name else frame[0]

    return _FRAME.sub(left, item.body or "")


# -- drafts that another program signed or encrypted ------------------------------------------


def _protection(item: Item | DraftSnapshot) -> str:
    """How the stored message of ``item`` is protected (:func:`~pyexchangeserver.compose.
    protection`). Only one that has a file such a message is made of is looked at: a save asks this
    before it holds its large-message slot, and reads nothing of the message until then."""
    if not any(base_type(a.content_type) in _PROTECTING_TYPES for a in item.attachments):
        return ""
    if isinstance(item, DraftSnapshot):
        return _protection_said(item.mime_blob and header_section(item.mime_blob))
    return _protection_said(stored_head(item))


def _protection_said(head: bytes | None) -> str:
    """How the message with this header block is protected, by what it says itself."""
    return "" if head is None else protection(parse_headers(head).get_content_type())


def _is_signature(row: Attachment | DraftAttachment) -> bool:
    return base_type(row.content_type) in _SIGNATURE_TYPES


def _unsigned(head: bytes) -> bytes:
    """The header block of a signed message for the ordinary one that is written in its place."""
    return edit_headers(head, remove=("Content-Type",))


def _ordinary(snapshot: DraftSnapshot) -> DraftSnapshot:
    """``snapshot`` of a draft that is changed here. A signed message is not the one that was signed
    any more: it is written anew from its fields and the signature goes, as when a phone changes
    it."""
    head = b"" if snapshot.mime_blob is None else header_section(snapshot.mime_blob)
    if _protection_said(head) != "signed":
        return snapshot
    files = tuple(a for a in snapshot.attachments if not _is_signature(a))
    return replace(snapshot, mime_blob=_unsigned(head), attachments=files)


def _make_ordinary(item: Item, *, planned: bool) -> None:
    """What :func:`_ordinary` does, to the stored draft: before its MIME is written, which was
    composed beforehand (``planned``) or is composed from ``item`` next."""
    head = stored_head(item)
    if head is None or _protection_said(head) != "signed":
        return
    for row in [a for a in item.attachments if _is_signature(a)]:
        item.attachments.remove(row)
    if not planned:
        item.mime_blob = _unsigned(head)


def _mailbox(session: Session, mailbox_id: int) -> Mailbox:
    mailbox = session.get(Mailbox, mailbox_id)
    assert mailbox is not None
    return mailbox


def attachments_cap(config: Config | None) -> int:
    """The attachment total one message may carry: the smaller of the upload limit and
    :data:`MAX_ATTACHMENTS_BYTES` (what :func:`add_file` holds a draft to)."""
    return (
        MAX_ATTACHMENTS_BYTES
        if config is None
        else min(config.web_max_body_bytes, MAX_ATTACHMENTS_BYTES)
    )


def _forwardable(
    session: Session,
    mailbox_id: int,
    source_mid: int,
    keep: Sequence[int],
    cap: int,
    message_id: str = "",
) -> tuple[list[Attachment], int]:
    """The original's chosen files that fit in ``cap`` bytes together (a forward is held to the
    same attachment total as :func:`add_file`), in order, and how many did not fit."""
    source = _original(session, mailbox_id, source_mid, message_id)
    if source is None:
        return [], 0
    taken: list[Attachment] = []
    total = 0
    left_out = 0
    for original in sorted(source.attachments, key=lambda a: a.attach_number):
        if original.attach_number not in keep:
            continue
        if total + (original.size or 0) > cap:
            left_out += 1
            continue
        total += original.size or 0
        taken.append(original)
    return taken, left_out


@dataclass(frozen=True, slots=True)
class _LeftOut:
    """The files a forward was to take along and cannot: their numbers in the original, and why, for
    the user to read. False when there are none."""

    numbers: tuple[int, ...] = ()
    why: str = ""

    def __bool__(self) -> bool:
        return bool(self.numbers)


def _left_out(
    source: Item | None, keep: Sequence[int], taken: Sequence[Attachment], cap: int
) -> _LeftOut:
    """What :func:`_forwardable` did not take of the files ``keep``: those that do not fit, and
    those that are not there (any more), as when the original itself is gone."""
    there = {a.attach_number for a in source.attachments} if source is not None else set()
    going = {a.attach_number for a in taken}
    numbers = tuple(n for n in dict.fromkeys(keep) if n not in going)
    missing = sum(1 for n in numbers if n not in there)
    why = []
    if missing:
        files = "1 attachment is" if missing == 1 else f"{missing} attachments are"
        gone = "there any more: the original message was deleted."
        why.append(f"{files} not {gone if source is None else 'in the original message any more.'}")
    if len(numbers) > missing:
        why.append(_over_cap(len(numbers) - missing, cap))
    return _LeftOut(numbers, " ".join(why))


def _copy_forwarded(
    session: Session,
    item: Item,
    files: Sequence[Attachment | DraftAttachment],
    ids: Sequence[int] = (),
) -> None:
    """The forwarded message's chosen ``files`` as the new draft's own rows.

    A file the store holds is not read and not hashed: the copy is a row that refers to the same
    blob as the original's (as :func:`~pyexchangeserver.store.
    service.copy_item` does for a copied item). The original's row is read in this transaction, so
    that a reference is taken from a row that is there: the row itself (``files`` are its rows, the
    transaction reading the original now), or, for the snapshot a save was planned from
    (:class:`~pyexchangeserver.outgoing.DraftAttachment`), the row of ``ids`` -- the caller has
    checked that the original is the message that was read (:func:`_same_original`). A row of the
    previous release's form has no blob to refer to (its bytes are in its old column), and a file
    whose row is gone has none; the bytes the caller holds are stored then, hashed by the flush, as
    they always were."""
    for position, original in enumerate(files):
        blob_id: int | None = None
        content_type = original.content_type  # (of a snapshot, what :func:`_read_forward` made it)
        if isinstance(original, Attachment):
            blob_id = original.blob_id
            content_type = _file_type(content_type, original.item)
        elif position < len(ids):
            # (the row is looked at again, and its file must be the length of the one that was read:
            # a reference is never taken to a file that is not the one the draft was composed of)
            found = session.execute(
                select(Attachment.blob_id, Attachment.content.size_sql()).where(
                    Attachment.id == ids[position]
                )
            ).first()
            if found is not None and found[1] == original.size:
                blob_id = found[0]
        row = Attachment(
            name=_file_label(original.name, original.content_type),
            content_type=content_type,
            content_id=None,
            is_inline=False,
            size=original.size,
        )
        if blob_id is not None:
            row.blob_id = blob_id
        else:
            row.content = original.content
        add_attachment(session, item, row)


def _blind_to_add(held: Iterable[tuple[int, str]], data: DraftData) -> list[Person]:
    """The Bcc people of ``data`` that a draft delivered from its composed headers lacks (a blind
    recipient is never in them), given the ``(kind, address)`` of the rows it has."""
    taken = {(int(kind), address.casefold()) for kind, address in held}
    return [p for p in data.bcc if (int(RecipientType.BCC), p.address.casefold()) not in taken]


def _create(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    identity: Identity,
    config: Config | None,
    forwarded: Sequence[Attachment | DraftAttachment] = (),
    plan: CreatePlan | None = None,
    forwarded_ids: Sequence[int] = (),
) -> Item:
    """Make the draft. Its first MIME (no files) is composed and read before the transaction when
    the save was planned (the page's body may be two million
    characters), and is composed and read here when it was not; a forward that takes the original's
    files along has its MIME composed again with them, so ``plan`` carries that MIME too, composed
    before the transaction. A plan is used only for the draft it was planned for; for any other the
    MIME is composed here. ``forwarded_ids`` are the rows of the original that ``forwarded`` (a
    snapshot of them) was read from: the draft's files refer to the blobs of those rows
    (:func:`_copy_forwarded`)."""
    mailbox = _mailbox(session, mailbox_id)
    message_id = web_message_id(data.compose_id, primary_domain(session, mailbox_id))
    planned = _create_plan_for(plan, identity, message_id)
    if planned is not None and planned.prepared is not None:
        # (the first message was composed and read before the transaction)
        item = store_delivery(
            session, mailbox, planned.prepared, folder_role=SpecialFolder.DRAFTS, config=config
        )
    else:
        raw = _raw_draft(identity, data, message_id)
        item = deliver(session, mailbox, raw, folder_role=SpecialFolder.DRAFTS, config=config)
    held = ((r.recipient_type, r.email_address) for r in item.recipients)
    for person in _blind_to_add(held, data):
        item.recipients.append(
            Recipient(
                recipient_type=RecipientType.BCC,
                email_address=person.address,
                display_name=header_safe(person.name),
            )
        )
    if data.unfinished:  # (what the reader of a header makes of "Dr. Ben Moor" is not what it says)
        _replace_rows(item, _rows(data, identity))
    _threading(item, data)
    if forwarded:
        _copy_forwarded(session, item, forwarded, forwarded_ids)
        session.refresh(item, ["attachments"])
        if planned is not None and _compose_inputs(item) == planned.assumed:
            if planned.mime is not None:
                item.mime_blob = as_stored(planned.mime, planned.cut)
                item.size = len(planned.mime)
        else:
            if planned is not None:
                logger.info(
                    "a web save is composed again inside its transaction: the new draft is not "
                    "the one that was planned"
                )
            refresh_mime(mailbox, item)
    item.is_read = True
    touch_item(session, item)
    return item


def _delivered_rows(parsed: ParsedMessage) -> list[DraftRecipient]:
    """The recipient rows that delivering a message makes of it (``delivery.store_delivery``: the
    From, the distinct Sender, then To, Cc and Reply-To), as plain values. A new draft's rows come
    from its composed headers, so this is how the compute step knows them before the draft exists;
    ``tests/web/mail/test_web_send.py`` holds it to what delivery stores."""
    rows: list[DraftRecipient] = []
    if parsed.sender is not None:
        rows.append(
            DraftRecipient(int(RecipientType.ORIG), parsed.sender.address, parsed.sender.name)
        )
    if parsed.actual_sender is not None:
        rows.append(
            DraftRecipient(
                int(RecipientType.SENDER), parsed.actual_sender.address, parsed.actual_sender.name
            )
        )
    for kind, addresses in (
        (RecipientType.TO, parsed.to),
        (RecipientType.CC, parsed.cc),
        (RecipientType.REPLY_TO, parsed.reply_to),
    ):
        rows += [DraftRecipient(int(kind), a.address, a.name) for a in addresses]
    return rows


def _compose_inputs(item: Item | DraftSnapshot) -> tuple[Any, ...]:
    """What composing a draft's MIME reads of it, but for the bytes of its files: the columns, the
    previous MIME, the rows and the properties. The MIME planned for a draft that does not exist
    yet is composed from this, as delivery will make it; the transaction checks that the draft it
    made is exactly that before it stores the MIME."""
    return (
        item.subject,
        item.body,
        item.native_body_type,
        item.mime_blob,
        tuple((int(r.recipient_type), r.email_address, r.display_name) for r in item.recipients),
        tuple(sorted((p.prop_key, p.value_text) for p in item.properties)),
        tuple(
            (a.attach_number, a.name, a.content_type, a.size)
            for a in sorted(item.attachments, key=lambda a: a.attach_number)
        ),
    )


@dataclass(frozen=True, slots=True)
class UpdatePlan:
    """What the compute step made of an edit of a draft, for the write to store.

    ``change_number`` is the draft's when it was read: the plan is for that draft and no other
    state of it, and the write uses it only while the draft still has that number (every change to
    a draft, its rows included, stamps a new one). ``identity`` is the sender the page chose, as
    the rows were composed with it. ``preview`` is the body's preview. ``mime`` is the draft's MIME
    composed from the rows the edit leaves; ``None`` when the draft cannot be recomposed (a signed
    or encrypted message keeps its bytes), as ``compose.refresh_mime`` says. For a draft that stays
    but for its sender (:func:`_stays`) it is the stored one with that sender, and there is no
    ``preview``."""

    change_number: int
    identity: Identity
    preview: str
    mime: bytes | None
    #: ``mime`` cut at its blank line and its body hashed, with no session and before the
    #: transaction, so that the flush that writes the row hashes
    #: nothing under the lock. None where ``mime`` is.
    cut: Mime | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class CreatePlan:
    """What the compute step made of a new draft, before the draft exists: the first message
    (``raw``, composed from the page's fields) and the reading of it that delivering it makes
    (``prepared``), for the sender ``identity`` and the Message-ID ``message_id`` they were made
    with; and, for a draft that takes a forward's files along, the MIME composed again with them:
    from ``assumed`` (:func:`_compose_inputs` of the draft as delivery will make it, files
    included). ``mime`` is as in :class:`UpdatePlan`."""

    identity: Identity
    message_id: str
    mime: bytes | None
    assumed: tuple[Any, ...]
    #: As :attr:`UpdatePlan.cut`.
    cut: Mime | None = field(default=None, compare=False, repr=False)
    #: The first message of the draft, and its reading.
    raw: bytes | None = field(default=None, compare=False, repr=False)
    prepared: PreparedDelivery | None = field(default=None, compare=False, repr=False)


SavePlan = UpdatePlan | CreatePlan


def _update_plan_for(plan: SavePlan | None, item: Item, identity: Identity) -> UpdatePlan | None:
    """``plan`` if it is the plan for ``item`` as it is now and for this sender, else ``None``
    (and a line in the log: the save is composed again, in the transaction, as it always was)."""
    if isinstance(plan, CreatePlan):
        # (the save was planned as the first save of a draft, and the draft has been made since:
        # another tab's save of the same compose. It is an edit now, composed here.)
        logger.info(
            "a web save is composed again inside its transaction: the draft was made since it was "
            "read"
        )
        return None
    if not isinstance(plan, UpdatePlan):
        return None
    moved = []
    if plan.change_number != item.change_number:
        moved.append("the draft")
    if plan.identity != identity:
        moved.append("the sender's addresses")
    if not moved:
        return plan
    logger.info(
        "a web save is composed again inside its transaction: %s changed since it was read",
        " and ".join(moved),
    )
    return None


def _create_plan_for(
    plan: CreatePlan | None, identity: Identity, message_id: str
) -> CreatePlan | None:
    """``plan`` if it is the plan for the draft :func:`_create` is making now, else ``None`` (and
    a line in the log that names nothing: the draft is composed here, as it always was): it was
    composed for a sender and a Message-ID, which says the domain of the mailbox's primary
    address, and either may have changed since."""
    if plan is None:
        return None
    moved = []
    if plan.identity != identity:
        moved.append("the sender's addresses")
    if plan.message_id != message_id:
        moved.append("the domain of the mailbox's address")
    if not moved:
        return plan
    logger.info(
        "a web save is composed again inside its transaction: %s changed since it was read",
        " and ".join(moved),
    )
    return None


def _update(
    session: Session,
    mailbox_id: int,
    item: Item,
    data: DraftData,
    identity: Identity,
    plan: SavePlan | None = None,
) -> bool:
    """Bring a draft in line with ``data``; False (nothing written) when it already is.

    Composing the draft's MIME again from its rows is whole-message work: with a ``plan`` for the
    draft as it is now it was done before the transaction and is stored here; without one (a direct
    caller, or a draft that moved since the plan was made) it is done here."""
    if _stays(item, data, _protection(item)):
        _write_sender(session, item, identity, _update_plan_for(plan, item, identity))
        return True
    rows = _rows(data, identity)
    if _unchanged(item, data, rows):
        return False
    planned = _update_plan_for(plan, item, identity)
    # The draft's row is written ONCE, by ``touch_item``, with its new MIME (blob I/O when it is
    # large): a flush before it (the lazy load of the property rows makes one) would UPDATE the
    # row for the subject and the body alone, which reads the old MIME back to build the record.
    with session.no_autoflush:
        _make_ordinary(item, planned=planned is not None)
        _replace_rows(item, rows)
        for row in item.attachments:  # (as :func:`_as_file`)
            row.name = _file_label(row.name, row.content_type)
            if row.is_inline:
                row.content_id = row.content_location = None
                row.is_inline = False
        item.subject = data.subject
        item.body = data.body
        item.native_body_type = 2
        item.body_preview = planned.preview if planned is not None else body_preview(data.body, 2)
        _threading(item, data)
        if planned is None:
            refresh_mime(_mailbox(session, mailbox_id), item)
        elif planned.mime is not None:
            item.mime_blob = as_stored(planned.mime, planned.cut)
            item.size = len(planned.mime)
    touch_item(session, item)
    return True


def _write_sender(
    session: Session, item: Item, identity: Identity, planned: UpdatePlan | None
) -> None:
    """Make ``item``, a draft that stays as it is stored (:func:`_stays`), one from ``identity``:
    in its rows and in the header block of its message, and nowhere else."""
    rows = [
        Recipient(
            recipient_type=r.recipient_type,
            email_address=r.email_address,
            display_name=r.display_name,
        )
        for r in item.recipients
        if r.recipient_type in _EDITED_KINDS - _SENDER_KINDS
    ]
    sender = Recipient(
        recipient_type=RecipientType.ORIG,
        email_address=identity.address,
        display_name=header_safe(identity.name),
    )
    with session.no_autoflush:  # (as :func:`_update`)
        if planned is not None:
            mime = planned.mime
        else:
            stored = item.mime_blob
            mime = None if stored is None else _from_the_panel(stored, identity)
        _replace_rows(item, [sender, *rows])
        if mime is not None:
            item.mime_blob = as_stored(mime, planned.cut if planned is not None else None)
            item.size = len(mime)
    touch_item(session, item)


def _unchanged(item: Item, data: DraftData, rows: Sequence[Recipient | DraftRecipient]) -> bool:
    """Whether ``item`` already says what ``data`` says (``rows`` is the recipients it says)."""
    return (
        (item.subject or "") == data.subject
        and (item.body or "").rstrip() == data.body.rstrip()
        and item.native_body_type == 2
        and _signature_of(item.recipients) == _signature_of(rows)
        and (_stored(item, MSG_REFERENCES) or "") == data.references.strip()
        and (_stored(item, MSG_IN_REPLY_TO) or "") == data.in_reply_to.strip()
        and (_stored(item, SOURCE_KEY) or "") == data.source
        and data.source_id in (None, _stored(item, SOURCE_ID_KEY) or "")
    )


_SENDER_KINDS = frozenset({RecipientType.ORIG, RecipientType.SENDER})
#: What the panel says of a draft's people. (It has one sender: a second one that another program
#: gave the draft, its own name or whoever writes for somebody else, goes with the first save.)
_EDITED_KINDS = _SENDER_KINDS | {RecipientType.TO, RecipientType.CC, RecipientType.BCC}


def _stored(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _resolve(
    session: Session,
    mailbox_id: int,
    compose_id: str,
    mid: int | None,
    *,
    held: bool = False,
) -> tuple[Item | None, DraftOutcome | None]:
    """The draft this save is for, or the outcome that says why there is none. A draft that is there
    was not sent, whatever else has the Message-ID of its compose (another device may have made a
    copy of it). ``held``: a message that waits for its time is said to do so; without, it is a
    draft that is gone."""
    if mid is not None:
        item = find_draft(session, mailbox_id, mid)
        if item is not None:
            return item, None
    left = _became(session, mailbox_id, compose_id, mid, held=held)
    if left is not None:
        return None, left
    if mid is not None:
        return None, DraftOutcome("gone")
    message_id = web_message_id(compose_id, primary_domain(session, mailbox_id))
    return _by_message_id(session, mailbox_id, message_id, SpecialFolder.DRAFTS), None


def _became(
    session: Session, mailbox_id: int, compose_id: str, mid: int | None, *, held: bool
) -> DraftOutcome | None:
    """``sent`` or ``held`` with the message that the draft of this compose became, or ``None``
    (as well when it is held and nobody wants to know: ``held``)."""
    domain = primary_domain(session, mailbox_id)
    ids = [web_message_id(compose_id, domain)]
    if mid is not None:
        ids.insert(0, web_message_id(_another_id(compose_id, mid), domain))
    outbox = (
        select(Item)
        .join(Folder, Folder.id == Item.folder_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Folder.special_role == SpecialFolder.OUTBOX.value,
            or_(Item.mid == mid, Item.internet_message_id.in_(ids)),
        )
    )
    waiting = [
        (item, due)
        for item in session.scalars(outbox)
        if (due := deferred_time_of(item)) is not None
    ]
    # (a draft keeps its ``mid`` in the Outbox: that one is it, whatever else has its Message-ID)
    itself = next(((item, due) for item, due in waiting if item.mid == mid), None)
    if itself is None:
        for message_id in ids:
            item = _by_message_id(session, mailbox_id, message_id, SpecialFolder.SENT)
            if item is not None:
                return DraftOutcome("sent", became=_as_it_became(item, None))
    found = itself or next(iter(waiting), None)
    if found is None or not held:
        return None
    return DraftOutcome("held", became=_as_it_became(*found))


def _as_it_became(item: Item, due: datetime | None) -> Became:
    return Became(item.mid, item.change_number, due, _attachment_infos(item))


def _resolve_for(
    session: Session, mailbox_id: int, user_id: int, data: DraftData, mid: int | None
) -> tuple[Item | None, DraftOutcome | None]:
    """:func:`_resolve` for what the page holds: of a message that has gone, or waits, it says
    whether that is what it says (:attr:`Became.earlier`)."""
    item, early = _resolve(session, mailbox_id, data.compose_id, mid, held=data.knows_held)
    if early is None or early.became is None:
        return item, early
    message = session.scalar(
        select(Item).where(Item.mailbox_id == mailbox_id, Item.mid == early.became.mid)
    )
    assert message is not None  # (read a moment ago)
    sender = _identity_for(identities(session, user_id), data.sender).address
    if not data.newer and _says_the_same(message, data, sender):
        return None, early
    return None, replace(early, became=replace(early.became, earlier=True))


def _is_taken(session: Session, message_id: str, draft: Item) -> bool:
    """Whether ``draft`` must not go out with this Message-ID, which its compose has: another
    message has it (one of the two is a copy), or it went out with it once itself (a message that
    was moved from Sent to Drafts). Whoever got that one may never see a second with the same."""
    if draft.date_sent is not None and draft.internet_message_id == message_id:
        return True
    others = select(Item.id).where(
        Item.mailbox_id == draft.mailbox_id,
        Item.internet_message_id == message_id,
        Item.id != draft.id,
    )
    return session.scalar(others.limit(1)) is not None


def _another_id(compose_id: str, mid: int) -> str:
    """The compose id for the draft ``mid`` in the place of one that is taken: the same whenever it
    is asked for, so that a Send that is repeated finds what the first one sent."""
    return hashlib.sha256(f"{compose_id}:{mid}".encode()).hexdigest()[:32]


def message_id_for(session: Session, compose_id: str, draft: Item) -> str:
    """The Message-ID that ``draft`` goes out with: its compose's (:func:`web_message_id`), or one
    of its own if that is taken. (The panel is given an id that is free. It may have been opened
    before the copy was made, or before the server was updated.)"""
    domain = primary_domain(session, draft.mailbox_id)
    message_id = web_message_id(compose_id, domain)
    if _is_taken(session, message_id, draft):
        return web_message_id(_another_id(compose_id, draft.mid), domain)
    return message_id


def answered_before(
    session: Session, mailbox_id: int, user_id: int, data: DraftData, mid: int | None
) -> DraftOutcome | None:
    """The answer to a Send or Send later of a message that has gone already or waits for its time
    (a second press, a retry after an answer that was lost, another tab); ``None`` when there is a
    draft to send, or nothing."""
    early = _resolve_for(session, mailbox_id, user_id, data, mid)[1]
    return early if early is not None and early.became is not None else None


@dataclass(frozen=True, slots=True)
class _ForwardFacts:
    """What a new draft's forward takes along, as the read step found it: the original's chosen
    files that fit (:func:`_forwardable`, numbered as the draft will number them) and which ones do
    not go, the original's change number (``None``: there is no such message) to tell whether they
    are still its files, and what the draft's MIME is composed from before the draft exists."""

    source_change_number: int | None
    files: tuple[DraftAttachment, ...]
    left_out: _LeftOut
    owner_address: str
    message_id: str
    #: The original's attachment rows the files are copies of, by id, and whether their content was
    #: read. The routes' read does not read it (a save waiting for its large-message slot must hold
    #: nothing): :func:`plan_saved` does, once it has the slot.
    ids: tuple[int, ...] = ()
    files_read: bool = True


@dataclass(frozen=True, slots=True)
class SaveFacts:
    """READ of a save (:func:`read_save`): plain values, no ORM object.

    ``outcome`` is the answer when the rows alone give one: the draft is gone or was sent, the
    posted change number is stale, there is nothing to save, a forward's files do not all fit and a
    Send must not go without them. Else the save has something to write: ``identity`` is the sender
    the page chose, ``snapshot`` the draft to edit as it is now (``None`` for a new draft) and
    ``forward`` the files a new draft takes along."""

    outcome: DraftOutcome | None = None
    identity: Identity | None = None
    snapshot: DraftSnapshot | None = None
    forward: _ForwardFacts | None = None
    #: A save the routes run reads no snapshot: it names the draft (``draft_id``) and says about
    #: what it weighs (``size``, from the columns' lengths), and :func:`plan_saved` reads the draft
    #: once it holds its large-message slot.
    draft_id: int | None = None
    size: int = 0
    #: A new draft's Message-ID, from the compose id and the owner's domain: what its first message
    #: is composed with before the draft exists.
    message_id: str = ""

    @property
    def creates(self) -> bool:
        """Whether the save makes a new draft (the page names none, and none is found by the
        compose id)."""
        return self.identity is not None and self.snapshot is None and self.draft_id is None

    @property
    def needs_plan(self) -> bool:
        """Whether there is a MIME to compose before the write: an edit of a draft, or a new
        draft, whose first message the page's body makes."""
        return self.snapshot is not None or self.draft_id is not None or self.creates


def _read_forward(
    session: Session,
    mailbox_id: int,
    data: DraftData,
    config: Config | None,
    *,
    content: bool = True,
) -> _ForwardFacts:
    assert data.forward_from is not None
    cap = attachments_cap(config)
    source = _original(session, mailbox_id, data.forward_from, data.forward_id)
    files, _ = _forwardable(
        session, mailbox_id, data.forward_from, data.forward_keep, cap, data.forward_id
    )
    return _ForwardFacts(
        source_change_number=source.change_number if source is not None else None,
        files=tuple(
            DraftAttachment(
                n,
                _file_label(a.name, a.content_type),
                _file_type(a.content_type, source),
                content_id=None,
                content_location=None,
                is_inline=False,
                size=a.size,
                content=a.content if content else None,
            )
            for n, a in enumerate(files)
        ),
        left_out=_left_out(source, data.forward_keep, files, cap),
        owner_address=_mailbox(session, mailbox_id).owner.primary_address,
        message_id=web_message_id(data.compose_id, primary_domain(session, mailbox_id)),
        ids=tuple(a.id for a in files),
        files_read=content,
    )


def _read_forward_files(
    read_factory: sessionmaker[Session], forward: _ForwardFacts
) -> _ForwardFacts:
    """``forward`` (read without its files' content) with the content, read in a read transaction
    of its own, a piece of each file at a time (blob I/O) where it is large."""
    with read_factory() as session:
        files = tuple(
            replace(f, content=Attachment.content.read_row(session, row_id))
            for f, row_id in zip(forward.files, forward.ids, strict=True)
        )
    return replace(forward, files=files, files_read=True)


def read_save(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    *,
    mid: int | None,
    change_number: int | None,
    force: bool = False,
    config: Config | None = None,
    sending: bool = False,
    snapshot: bool = True,
) -> SaveFacts:
    """READ of :func:`save_draft`: the checks it makes before it writes, in its order, with cheap
    reads; and, when something has to be composed, the draft as a snapshot, loaded here so that the
    read ends before the composing starts (a read snapshot held through it would stop every
    checkpoint). A read-only session is enough.

    ``snapshot`` False is how the routes read: the draft is not read, only weighed
    (``SaveFacts.size``), because it is read by :func:`plan_saved` once the save holds its
    large-message slot, and a save waiting for one holds nothing."""
    item, early = _resolve_for(session, mailbox_id, user_id, data, mid)
    if early is not None:
        return SaveFacts(outcome=early)
    identity = _identity_for(identities(session, user_id), data.sender)
    if item is None:
        forward = None
        if data.forward_from is not None and data.forward_keep:
            forward = _read_forward(session, mailbox_id, data, config, content=snapshot)
            if forward.left_out and sending:
                return SaveFacts(outcome=_without(forward.left_out))
        weight = sum(f.size for f in forward.files) * 4 // 3 if forward is not None else 0
        return SaveFacts(
            identity=identity,
            forward=forward,
            size=weight + len(data.body),
            message_id=web_message_id(data.compose_id, primary_domain(session, mailbox_id)),
        )
    if not force and change_number is not None and item.change_number != change_number:
        return SaveFacts(outcome=DraftOutcome("conflict", item.mid, item.change_number))
    settled = _settled(item, data, identity)
    if settled is not None:
        return SaveFacts(outcome=settled)
    if not snapshot:
        weight = outgoing.draft_sizes(session, item.id).wire(body=len(data.body))
        return SaveFacts(identity=identity, draft_id=item.id, size=weight)
    return SaveFacts(identity=identity, snapshot=_read_to_save(session, item, data))


def _read_to_save(session: Session, item: Item, data: DraftData) -> DraftSnapshot:
    """The draft ``item`` as :func:`_plan_update` needs it: one that stays but for its sender
    without its files."""
    files = not _stays(item, data, _protection(item))
    return outgoing.read_draft_snapshot(session, item, files=files)


def _settled(item: Item, data: DraftData, identity: Identity) -> DraftOutcome | None:
    """The answer to a save that has nothing to write to ``item`` or may not write it: the draft
    says what the page holds already, or it is encrypted. ``None`` when there is something to
    save."""
    guarded = _protection(item)
    if _stays(item, data, guarded):
        return _as_it_is(item) if _is_from(item, identity) else None
    if _unchanged(item, data, _row_records(data, identity)):
        return _as_it_is(item)
    # (a page from before the update does not say that nothing was changed)
    if guarded and _says_the_same(item, data, identity.address):
        return _as_it_is(item)
    return _locked(item) if guarded == "sealed" else None


def _stays(item: Item | DraftSnapshot, data: DraftData, guarded: str) -> bool:
    """Whether the message of the draft ``item`` stays as it is stored but for its sender
    (:func:`_is_from`): the page says that nothing was changed. (Its people are looked at all the
    same: nobody who is not in the panel gets it on the page's word. The panel of an encrypted draft
    has no way to change them.)"""
    return data.unchanged and (guarded == "sealed" or _goes_to(item) == _addressed(data))


def _is_from(item: Item, identity: Identity) -> bool:
    """Whether the stored draft ``item`` goes out from the sender the panel shows, now or when its
    time comes. It does not when it names an address that is not the user's (an alias that was taken
    away, another account of the same program, somebody whose mail is used again), nobody, somebody
    else beside the user, or the address without the user's name, as the iPhone writes it, or with
    another one."""
    named = [r for r in item.recipients if r.recipient_type in _SENDER_KINDS]
    own = fold_address(identity.address)
    if [(r.recipient_type, fold_address(r.email_address)) for r in named] != [
        (RecipientType.ORIG, own)
    ]:
        return False
    if (name := header_safe(identity.name)) and named[0].display_name != name:
        return False
    head = stored_head(item)
    if head is None:
        return True
    said = read_identity_headers(head)
    return [fold_address(a) for a in said.from_addresses] == [own] and not said.has_sender


def _from_the_panel(raw: bytes, identity: Identity) -> bytes:
    """The stored message ``raw`` from the sender ``identity``. The rest of it keeps its bytes: the
    text, the pictures that stand in it, a signature."""
    return edit_headers(
        straighten_headers(raw),
        remove=("From", "Sender"),
        add=[("From", format_address(header_safe(identity.name), identity.address))],
    )


def _as_it_is(item: Item) -> DraftOutcome:
    return DraftOutcome("ok", item.mid, item.change_number, attachments=_attachment_infos(item))


def _locked(item: Item) -> DraftOutcome:
    return DraftOutcome("invalid", item.mid, item.change_number, SEALED_NOTICE)


def _says_the_same(item: Item, data: DraftData, sender: str) -> bool:
    """Whether the stored message ``item`` says what the page holds: from the same address, to the
    same people, the same subject and text. (Not its looks: the editor writes what another program
    wrote in its own way. A page knows by itself whether it was changed since,
    :attr:`DraftData.unchanged` and :attr:`DraftData.newer`.)"""

    def squeezed(text: str | None) -> str:
        return " ".join((text or "").split())

    senders = {
        fold_address(r.email_address)
        for r in item.recipients
        if r.recipient_type == RecipientType.ORIG
    }
    if senders != {fold_address(sender)} or _goes_to(item) != _addressed(data):
        return False
    if squeezed(item.subject) != squeezed(data.subject):
        return False
    text = html_to_text(_for_the_editor(item))
    return squeezed(text) == squeezed(html_to_text(data.body))


def _goes_to(item: Item | DraftSnapshot) -> set[tuple[int, str]]:
    """Everybody the stored message ``item`` goes to: in which line, and the address."""
    kinds = (RecipientType.TO, RecipientType.CC, RecipientType.BCC)
    return {
        (int(r.recipient_type), fold_address(r.email_address))
        for r in item.recipients
        if r.recipient_type in kinds
    }


def _addressed(data: DraftData) -> set[tuple[int, str]]:
    """Everybody the page's message goes to, as :func:`_goes_to`."""
    groups = (
        (RecipientType.TO, data.to),
        (RecipientType.CC, data.cc),
        (RecipientType.BCC, data.bcc),
    )
    return {(int(kind), fold_address(p.address)) for kind, group in groups for p in group}


def _cut(mime: bytes | None) -> Mime | None:
    """``mime``, a draft's MIME composed with no session, cut at its blank line and its body
    hashed: the hashing the flush that writes the row would do under the write lock, done where
    nothing is held. None for a draft that is not recomposed."""
    return None if mime is None else Mime(mime)


def _plan_update(
    snapshot: DraftSnapshot, data: DraftData, identity: Identity, *, wait: bool
) -> UpdatePlan:
    """The draft ``snapshot`` with ``data`` written into it, and its MIME composed from that: what
    :func:`_update` writes into the rows, without a session."""
    if _stays(snapshot, data, _protection(snapshot)):
        raw = snapshot.mime_blob
        with large_message_slot(snapshot.wire_size, wait=wait):
            mime = None if raw is None else _from_the_panel(raw, identity)
            return UpdatePlan(snapshot.change_number, identity, "", mime, _cut(mime))
    updated = replace(
        snapshot,
        subject=data.subject,
        body=data.body,
        native_body_type=2,
        recipients=(
            *(r for r in snapshot.recipients if r.recipient_type not in _EDITED_KINDS),
            *_row_records(data, identity),
        ),
        attachments=tuple(_as_file(a) for a in snapshot.attachments),
        properties=_threaded(snapshot.properties, data),
    )
    draft = outgoing.draft_from_snapshot(_ordinary(updated))
    with large_message_slot(updated.wire_size, wait=wait):
        refreshed = refresh_mime(draft.folder.mailbox, draft)
    mime = draft.mime_blob if refreshed else None
    return UpdatePlan(
        snapshot.change_number, identity, body_preview(data.body, 2), mime, _cut(mime)
    )


def _plan_forwarded(
    forward: _ForwardFacts, data: DraftData, identity: Identity, *, wait: bool
) -> CreatePlan:
    """The MIME of a new draft that takes ``forward``'s files along: the draft as delivery will
    make it from its first MIME (:func:`_delivered_rows`, the blind rows, the threading
    properties), and the files, composed as :func:`_create` composes it."""
    raw = _raw_draft(identity, data, forward.message_id)
    prepared = prepare_delivery(raw)  # (read once: for the rows here, and for the draft's own)
    rows = _delivered_rows(prepared.parsed)
    parsed = prepared.parsed
    for person in _blind_to_add(((r.recipient_type, r.email_address) for r in rows), data):
        rows.append(
            DraftRecipient(int(RecipientType.BCC), person.address, header_safe(person.name))
        )
    if data.unfinished:
        rows = [r for r in rows if r.recipient_type not in _EDITED_KINDS]
        rows += _row_records(data, identity)
    assumed = DraftSnapshot(
        item_id=0,
        mid=0,
        change_number=0,
        message_class="IPM.Note",
        subject=parsed.subject,
        body=parsed.native_body,
        native_body_type=parsed.native_body_type,
        mime_blob=raw,
        folder_role=SpecialFolder.DRAFTS.value,
        owner_address=forward.owner_address,
        recipients=tuple(rows),
        attachments=forward.files,
        properties=_threaded((), data),
    )
    draft = outgoing.draft_from_snapshot(assumed)
    with large_message_slot(assumed.wire_size, wait=wait):
        refreshed = refresh_mime(draft.folder.mailbox, draft)
    mime = draft.mime_blob if refreshed else None
    return CreatePlan(
        identity,
        forward.message_id,
        mime,
        _compose_inputs(assumed),
        _cut(mime),
        raw=raw,
        prepared=prepared,
    )


def _plan_created(
    facts: SaveFacts, data: DraftData, identity: Identity, *, wait: bool
) -> CreatePlan:
    """A new draft's first message, composed from the page's fields as :func:`_create` composes it,
    and read as delivering it reads it (a whole parse of a body of up to two million characters):
    both before the transaction that stores the draft."""
    with large_message_slot(facts.size, wait=wait):
        raw = _raw_draft(identity, data, facts.message_id)
        prepared = prepare_delivery(raw)
    return CreatePlan(identity, facts.message_id, None, (), raw=raw, prepared=prepared)


def plan_save(facts: SaveFacts, data: DraftData, *, wait: bool = True) -> SavePlan | None:
    """COMPUTE of :func:`save_draft`, with no session: the MIME of the draft the save leaves,
    composed from the snapshot (an edit) or from what delivery will make (a forward's first save
    with files), and a new draft's first message and its reading. ``None`` when there is nothing
    to compose: a save that edits no draft and makes none.

    A large draft takes a large-message slot while it is composed (the compose peaks at several
    times the files): ``wait`` is whether it may wait for one, which a step that runs before the
    write transaction does and one inside it never does."""
    if facts.identity is None:
        return None
    if facts.snapshot is not None:
        return _plan_update(facts.snapshot, data, facts.identity, wait=wait)
    if facts.forward is not None and facts.forward.files:
        return _plan_forwarded(facts.forward, data, facts.identity, wait=wait)
    if facts.creates and facts.message_id:
        return _plan_created(facts, data, facts.identity, wait=wait)
    return None


def plan_saved(
    _factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    facts: SaveFacts,
    data: DraftData,
) -> tuple[SavePlan | None, _ForwardFacts | None]:
    """COMPUTE of a save as the routes run it (``DbWork.settle``: no session is open when this
    starts, and none across the waiting or the composing): the plan, and the forward's files for the
    write (``facts.forward``, with their content read when the routes' read left it unread).

    A save that edits a draft, or takes the files of a message along, takes its large-message slot
    FIRST, waiting for it if it must, then reads the draft (or the files) in a read transaction of
    its own and composes the MIME with no session at all (:func:`plan_save`). It used to read them
    in its read step, so a save waiting for its slot held the draft's MIME and every file (about
    twice the draft in memory). A draft that has gone since is not planned for (``None``): the
    write answers for it as it always did.
    """
    forward = facts.forward
    if facts.draft_id is not None:
        with large_message_slot(facts.size, wait=True):
            with read_factory() as session:
                item = session.get(Item, facts.draft_id)
                if item is None:
                    return None, forward
                snapshot = _read_to_save(session, item, data)
            return plan_save(replace(facts, snapshot=snapshot, draft_id=None), data), forward
    if forward is not None and forward.files and not forward.files_read:
        with large_message_slot(facts.size, wait=True):
            forward = _read_forward_files(read_factory, forward)
            return plan_save(replace(facts, forward=forward), data), forward
    return plan_save(facts, data), forward


def _same_original(source: Item | None, forward: _ForwardFacts) -> bool:
    return (source.change_number if source is not None else None) == forward.source_change_number


def _without(left_out: _LeftOut) -> DraftOutcome:
    """The answer to a Send of a forward that cannot take all of its files along: it does not go."""
    return DraftOutcome("invalid", error=left_out.why, left_out=left_out.numbers)


def write_save(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    *,
    mid: int | None,
    change_number: int | None,
    force: bool = False,
    config: Config | None = None,
    sending: bool = False,
    forward: _ForwardFacts | None = None,
    plan: SavePlan | None = None,
) -> DraftOutcome:
    """WRITE of :func:`save_draft`: its checks and answers again, as they were (a draft that is
    gone or sent, a change number that moved), then the rows, with the MIME of ``plan`` when it is
    the plan for the draft as it is now. Anything that moved since the read is dealt with as it
    always was, in this transaction: the MIME is composed here, a forward's files are copied from
    the original as it is now."""
    item, early = _resolve_for(session, mailbox_id, user_id, data, mid)
    if early is not None:
        return early
    identity = _identity_for(identities(session, user_id), data.sender)
    cap = attachments_cap(config)
    if item is None:
        files: Sequence[Attachment | DraftAttachment] = ()
        ids: Sequence[int] = ()
        left_out = _LeftOut()
        planned: CreatePlan | None = plan if isinstance(plan, CreatePlan) else None
        if data.forward_from is not None and data.forward_keep:
            source = _original(session, mailbox_id, data.forward_from, data.forward_id)
            if forward is not None and _same_original(source, forward):
                files, left_out, ids = forward.files, forward.left_out, forward.ids
            else:
                planned = None
                if forward is not None:
                    logger.info(
                        "a web save copies the files again inside its transaction: the message "
                        "forwarded changed since it was read"
                    )
                taken, _ = _forwardable(
                    session, mailbox_id, data.forward_from, data.forward_keep, cap, data.forward_id
                )
                files, left_out = taken, _left_out(source, data.forward_keep, taken, cap)
        if left_out and sending:
            return _without(left_out)
        item = _create(session, mailbox_id, user_id, data, identity, config, files, planned, ids)
        kept = sorted(set(data.forward_keep) - set(left_out.numbers)) if files else []
        return DraftOutcome(
            "ok",
            item.mid,
            item.change_number,
            attachments=_attachment_infos(item),
            note=left_out.why,
            forwarded=tuple(kept),
        )
    if not force and change_number is not None and item.change_number != change_number:
        return DraftOutcome("conflict", item.mid, item.change_number)
    settled = _settled(item, data, identity)
    if settled is not None:
        return settled
    _update(session, mailbox_id, item, data, identity, plan)
    return _as_it_is(item)


def save_draft(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    *,
    mid: int | None,
    change_number: int | None,
    force: bool = False,
    config: Config | None = None,
    sending: bool = False,
) -> DraftOutcome:
    """Create the draft (first save) or update it (later saves). A late save after the send is
    ``sent``; a draft changed elsewhere since ``change_number`` is a ``conflict`` unless
    ``force``.

    A forward's first save takes the original's chosen files along as far as a message may carry
    them (:func:`attachments_cap`). The files that do not fit are left out and the outcome's
    ``note`` says so; when ``sending`` nothing is made instead (``invalid``), so a message never
    goes out without files the sender was shown.

    All three phases (:func:`read_save`, :func:`plan_save`, :func:`write_save`) in line on
    ``session``, for a caller that is in its own transaction. The routes run them one after the
    other, only the last inside a write transaction (``compose_routes``)."""
    facts = read_save(
        session,
        mailbox_id,
        user_id,
        data,
        mid=mid,
        change_number=change_number,
        force=force,
        config=config,
        sending=sending,
    )
    if facts.outcome is not None:
        return facts.outcome
    return write_save(
        session,
        mailbox_id,
        user_id,
        data,
        mid=mid,
        change_number=change_number,
        force=force,
        config=config,
        sending=sending,
        forward=facts.forward,
        plan=plan_save(facts, data, wait=False),
    )


def _over_cap(count: int, cap: int) -> str:
    megabytes = max(1, cap // (1024 * 1024))
    files = "1 attachment does" if count == 1 else f"{count} attachments do"
    return f"{files} not fit: a message can carry {megabytes} MB of attachments."


def draft_state(
    session: Session, mailbox_id: int, compose_id: str, mid: int | None, change_number: int | None
) -> DraftOutcome:
    """The draft as it is, for a request that changes nothing: ``ok`` with its files, ``conflict``
    when it has changed since ``change_number``, ``sent``, ``held`` or ``gone``."""
    item, early = _resolve(session, mailbox_id, compose_id, mid, held=True)
    if early is not None:
        return early
    if item is None:
        return DraftOutcome("gone")
    return _stale(item, change_number) or DraftOutcome(
        "ok", item.mid, item.change_number, attachments=_attachment_infos(item)
    )


def discard_draft(
    session: Session, mailbox_id: int, mid: int, change_number: int | None = None
) -> bool:
    """Delete a draft for good ("Don't Save" on a message that was only ever a draft here). False
    when there is none, or when it has changed since ``change_number``: what was written on
    another device meanwhile stays."""
    item = find_draft(session, mailbox_id, mid)
    if item is None or _stale(item, change_number) is not None:
        return False
    delete_item(session, item)
    return True


# --------------------------------------------------------------------------------------------
# Attachments
# --------------------------------------------------------------------------------------------


def attachments_total(item: Item) -> int:
    return sum(a.size or 0 for a in item.attachments)


def attachments_room(session: Session, mailbox_id: int, mid: int, cap: int) -> int | None:
    """How many more attachment bytes the draft may take (``None``: no such draft here)."""
    item = find_draft(session, mailbox_id, mid)
    if item is None:
        return None
    return max(0, min(cap, MAX_ATTACHMENTS_BYTES) - attachments_total(item))


def _file_name(name: str) -> str:
    """The name a client gave a file, as one clean line without any directory."""
    return (
        header_safe(strip_xml_illegal(re.split(r"[\\/]", name)[-1]))[:255].strip() or "attachment"
    )


@dataclass(frozen=True, slots=True)
class AttachmentFacts:
    """READ of an upload or of the removal of a file (:func:`read_upload`, :func:`read_removal`):
    plain values, no ORM object.

    ``outcome`` is the answer when the rows alone give one: the draft is gone, the posted change
    number is stale, the file does not fit, or (a removal) the file is not there. Else ``snapshot``
    is the draft as it is now, for the compute step to compose its new MIME from."""

    outcome: DraftOutcome | None = None
    snapshot: DraftSnapshot | None = None
    #: What the routes read instead of the snapshot: the draft's id and about what the message will
    #: weigh once the change is made (from the columns' lengths), for :func:`plan_uploaded` and
    #: :func:`plan_removed`, which read the draft once they hold their large-message slot.
    draft_id: int | None = None
    size: int = 0


@dataclass(frozen=True, slots=True)
class AttachmentPlan:
    """What the compute step made of an upload or a removal, for the write to store.

    ``change_number`` is the draft's when it was read and ``owner_address`` the primary address of
    the mailbox's owner then (the From of a draft that has no originator row): the plan is for that
    draft and no other state of it, and the write uses it only while the draft still has that number
    (every change to a draft, its files included, stamps a new one) and its mailbox that owner.
    ``mime`` is the draft's MIME composed from the files the change leaves; ``None`` when the draft
    cannot be recomposed (a signed or encrypted message keeps its bytes), as
    ``compose.refresh_mime`` says."""

    change_number: int
    owner_address: str
    mime: bytes | None
    #: As :attr:`UpdatePlan.cut`.
    cut: Mime | None = field(default=None, compare=False, repr=False)
    #: The uploaded file, hashed before the transaction (None for a removal).
    file: Blob | None = field(default=None, compare=False, repr=False)


def _stale(item: Item, change_number: int | None) -> DraftOutcome | None:
    """The conflict answer when the page's ``change_number`` is not the draft's, else ``None`` (the
    page sent none, or it is current)."""
    if change_number is not None and item.change_number != change_number:
        return DraftOutcome("conflict", item.mid, item.change_number)
    return None


def _upload_refusal(
    item: Item, change_number: int | None, size: int, cap: int
) -> DraftOutcome | None:
    """The answer when ``item`` cannot take a file of ``size`` bytes (the page's change number is
    stale, or the attachments would pass what a message may carry), else ``None``. The read step and
    the write make this check alike: the one that decides is the write's."""
    stale = _stale(item, change_number)
    if stale is not None:
        return stale
    if _protection(item) == "sealed":
        return _locked(item)
    if attachments_total(item) + size > min(cap, MAX_ATTACHMENTS_BYTES):
        return DraftOutcome("invalid", item.mid, item.change_number, "The attachments are too big.")
    return None


def _removal_answer(item: Item, number: int, change_number: int | None) -> DraftOutcome | None:
    """The answer when nothing is taken off ``item``: the page's change number is stale, the file
    ``number`` is not there, or the message is encrypted; else ``None``. Asked by the read step and
    the write alike, as :func:`_upload_refusal`."""
    stale = _stale(item, change_number)
    if stale is not None:
        return stale
    if not any(file.number == number for file in _attachment_infos(item)):
        return _as_it_is(item)
    return _locked(item) if _protection(item) == "sealed" else None


def read_upload(
    session: Session,
    mailbox_id: int,
    mid: int,
    *,
    size: int,
    change_number: int | None,
    cap: int,
    snapshot: bool = True,
) -> AttachmentFacts:
    """READ of :func:`add_file`: its checks in their order, with cheap reads (the draft is gone, the
    page's change number is stale, a file of ``size`` bytes does not fit under ``cap``), and, when
    none answers, the draft as a snapshot, loaded here so that the read ends before the composing
    starts (a read snapshot held through it would stop every checkpoint). A read-only session is
    enough.

    ``snapshot`` False is how the routes read: the draft is only weighed (with the new file in it),
    and :func:`plan_uploaded` reads it once the upload holds its large-message slot."""
    item = find_draft(session, mailbox_id, mid)
    if item is None:
        return AttachmentFacts(DraftOutcome("gone"))
    refused = _upload_refusal(item, change_number, size, cap)
    if refused is not None:
        return AttachmentFacts(refused)
    if not snapshot:
        weight = outgoing.draft_sizes(session, item.id).wire(extra_files=size)
        return AttachmentFacts(draft_id=item.id, size=weight)
    return AttachmentFacts(snapshot=outgoing.read_draft_snapshot(session, item))


def read_removal(
    session: Session,
    mailbox_id: int,
    mid: int,
    number: int,
    change_number: int | None,
    snapshot: bool = True,
) -> AttachmentFacts:
    """READ of :func:`remove_file`, as :func:`read_upload` is of :func:`add_file`. A file that is
    not there is answered here with the draft as it is (nothing is written, as before)."""
    item = find_draft(session, mailbox_id, mid)
    if item is None:
        return AttachmentFacts(DraftOutcome("gone"))
    answer = _removal_answer(item, number, change_number)
    if answer is not None:
        return AttachmentFacts(answer)
    if not snapshot:
        weight = outgoing.draft_sizes(session, item.id, without=number).wire()
        return AttachmentFacts(draft_id=item.id, size=weight)
    return AttachmentFacts(snapshot=outgoing.read_draft_snapshot(session, item))


def _plan_attachments(
    snapshot: DraftSnapshot, updated: DraftSnapshot, *, wait: bool
) -> AttachmentPlan:
    """The MIME of the draft ``updated`` (``snapshot`` with its files changed), composed from its
    rows as ``compose.refresh_mime`` composes it. A large draft takes a large-message slot while it
    is composed (the compose peaks at several times the files), sized as a save sizes its own:
    ``wait`` is whether it may wait for one, which a step that runs before the write transaction
    does and one inside it never does."""
    draft = outgoing.draft_from_snapshot(updated)
    with large_message_slot(updated.wire_size, wait=wait):
        refreshed = refresh_mime(draft.folder.mailbox, draft)
    mime = draft.mime_blob if refreshed else None
    return AttachmentPlan(snapshot.change_number, snapshot.owner_address, mime, _cut(mime))


def plan_upload(
    facts: AttachmentFacts, name: str, content_type: str, content: bytes, *, wait: bool = True
) -> AttachmentPlan:
    """COMPUTE of :func:`add_file`, with no session: the draft's MIME composed from the snapshot
    with the new file added exactly as the write will store it (its number is the next one,
    ``store.add_attachment``'s; its other columns are those :func:`add_file` gives the row)."""
    assert facts.snapshot is not None
    snapshot = _ordinary(facts.snapshot)
    number = max((a.attach_number for a in snapshot.attachments), default=-1) + 1
    row = DraftAttachment(
        number, _file_name(name), content_type, None, None, False, len(content), content
    )
    updated = replace(snapshot, attachments=(*snapshot.attachments, row))
    plan = _plan_attachments(snapshot, updated, wait=wait)
    # (the file is hashed here too, before the transaction: the row that is written for it, and the
    # blob it is found by, are the flush's otherwise, under the lock)
    return replace(plan, file=Blob(content) if type(content) is bytes else None)


def plan_removal(facts: AttachmentFacts, number: int, *, wait: bool = True) -> AttachmentPlan:
    """COMPUTE of :func:`remove_file`, with no session: the draft's MIME composed from the snapshot
    without the file ``number``."""
    assert facts.snapshot is not None
    snapshot = _ordinary(facts.snapshot)
    left = tuple(a for a in snapshot.attachments if a.attach_number != number)
    body = _without_picture(snapshot, number)
    return _plan_attachments(snapshot, replace(snapshot, attachments=left, body=body), wait=wait)


def _read_for_plan(
    read_factory: sessionmaker[Session], facts: AttachmentFacts
) -> AttachmentFacts | None:
    """``facts`` with the draft read (the files too: the MIME is composed from them), in a read
    transaction of its own; ``None`` when the draft has gone since."""
    assert facts.draft_id is not None
    with read_factory() as session:
        item = session.get(Item, facts.draft_id)
        if item is None:
            return None
        return replace(facts, snapshot=outgoing.read_draft_snapshot(session, item), draft_id=None)


def plan_uploaded(
    _factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    facts: AttachmentFacts,
    name: str,
    content_type: str,
    content: bytes,
) -> AttachmentPlan | None:
    """COMPUTE of an upload as the routes run it (``DbWork.settle``: no session is open when this
    starts, and none across the waiting or the composing): the large-message slot first, waiting
    for it if it must, then the draft read in a read transaction of its own, then the MIME composed
    (:func:`plan_upload`). ``None`` for a draft that has gone since: the write answers for it."""
    if facts.draft_id is None:
        return plan_upload(facts, name, content_type, content)
    with large_message_slot(facts.size, wait=True):
        found = _read_for_plan(read_factory, facts)
        return None if found is None else plan_upload(found, name, content_type, content)


def plan_removed(
    _factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    facts: AttachmentFacts,
    number: int,
) -> AttachmentPlan | None:
    """COMPUTE of a removal as the routes run it, as :func:`plan_uploaded` is of an upload."""
    if facts.draft_id is None:
        return plan_removal(facts, number)
    with large_message_slot(facts.size, wait=True):
        found = _read_for_plan(read_factory, facts)
        return None if found is None else plan_removal(found, number)


def _plan_for(
    plan: AttachmentPlan | None, item: Item, mailbox: Mailbox, what: str
) -> AttachmentPlan | None:
    """``plan`` if it is the plan for ``item`` as it is now, else ``None``. A plan that is not (a
    save, or another upload, landed since it was read) is said so in the log, with no address and no
    file name in the line: the MIME is composed again in the transaction, as it always was."""
    if plan is None:
        return None
    moved = []
    if plan.change_number != item.change_number:
        moved.append("the draft")
    if plan.owner_address != mailbox.owner.primary_address:
        moved.append("the mailbox owner's address")
    if not moved:
        return plan
    logger.info(
        "a web %s is composed again inside its transaction: %s changed since it was read",
        what,
        " and ".join(moved),
    )
    return None


def _lean_cache(
    session: Session, *blobs: bytes | Blob | Mime | None
) -> AbstractContextManager[None]:
    """The connection's page cache cut for the length of the block when one of ``blobs`` is large
    (:func:`~pyexchangeserver.store.blobio.lean_page_cache`): the INSERT of a file and the UPDATE of
    the MIME, each as a ``zeroblob``, run every page of it through the cache."""
    if not any(blob is not None and is_large(len(blob)) for blob in blobs):
        return nullcontext()
    connection = blob_connection(session)
    return lean_page_cache(connection) if connection is not None else nullcontext()


def _write_item(session: Session, item: Item, mime: bytes | Mime | None) -> None:
    """The item's row after a file was added or taken off, written ONCE: the files reloaded, the
    change number and, for a draft that can be recomposed, the MIME composed beforehand and its
    size.

    ``compose.attach_to_draft`` and ``detach_from_draft`` (``touch="always"``) bump the change
    number twice: once for the row, once for the MIME. Both numbers are taken from the
    mailbox's counter here too, and the item has the second, so the numbers and the rows are what
    they were; but the item is written once, not twice. A draft that cannot be recomposed
    (``mime`` is None) keeps its own MIME. The MIME goes into the blob store with the flush (the
    row holds its header block and the reference to the new body), so the row is small however
    large the draft is."""
    session.refresh(item, ["attachments"])
    item.change_number = allocate_change_numbers(session, item.mailbox_id, 2)[1]
    if mime is not None:
        item.mime_blob = mime
        item.size = len(mime)
    session.flush()


def _attach_planned(
    session: Session, item: Item, attachment: Attachment, mime: bytes | Mime | None
) -> None:
    """``attach_to_draft(touch="always")`` for a draft whose MIME was composed beforehand: the row
    with the next number (``store.add_attachment``'s rule), then :func:`_write_item`."""
    with _lean_cache(session, attachment.content, mime):
        attachment.attach_number = session.execute(
            select(func.coalesce(func.max(Attachment.attach_number) + 1, 0)).where(
                Attachment.item_id == item.id
            )
        ).scalar_one()
        attachment.item_id = item.id
        session.add(attachment)
        session.flush()
        _write_item(session, item, mime)


def _detach_planned(
    session: Session, target: Attachment, mime: bytes | Mime | None, body: str | None
) -> None:
    """``detach_from_draft(touch="always")`` for a draft whose MIME was composed beforehand: the row
    deleted (``store.remove_attachment``), then :func:`_write_item`, with the ``body`` that is left
    (:func:`_without_picture`)."""
    with _lean_cache(session, mime):
        item = target.item
        session.delete(target)
        session.flush()
        item.body = body
        _write_item(session, item, mime)


def add_file(
    session: Session,
    mailbox_id: int,
    mid: int,
    *,
    name: str,
    content_type: str,
    content: bytes,
    change_number: int | None,
    cap: int,
    plan: AttachmentPlan | None = None,
) -> DraftOutcome:
    """Attach a file to a draft and bring its MIME up to date: the WRITE of an upload.

    Composing the draft's MIME again from every file is whole-message work: with a ``plan`` for the
    draft as it is now (:func:`plan_upload`) it was done before the transaction and is stored here,
    with the file and the two change numbers; without one (a direct caller, or a draft that moved
    since the plan was made) it is done here, as it always was. The checks are made again either
    way, with the same cheap reads as :func:`read_upload`."""
    item = find_draft(session, mailbox_id, mid)
    if item is None:
        return DraftOutcome("gone")
    refused = _upload_refusal(item, change_number, len(content), cap)
    if refused is not None:
        return refused
    mailbox = _mailbox(session, mailbox_id)
    # (the file as the plan hashed it, if it was made of these bytes: the flush puts it as it is)
    hashed = plan.file if plan is not None and plan.file is not None else None
    attachment = Attachment(
        name=_file_name(name),
        content_type=content_type,
        is_inline=False,
        size=len(content),
        content=hashed if hashed is not None and hashed.is_of(content) else content,
    )
    planned = _plan_for(plan, item, mailbox, "upload")
    _make_ordinary(item, planned=planned is not None)
    if planned is None:
        attach_to_draft(session, mailbox, item, attachment, touch="always")
    else:
        _attach_planned(session, item, attachment, as_stored(planned.mime, planned.cut))
    return _as_it_is(item)


def remove_file(
    session: Session,
    mailbox_id: int,
    mid: int,
    number: int,
    change_number: int | None,
    plan: AttachmentPlan | None = None,
) -> DraftOutcome:
    """Take a file off a draft and bring its MIME up to date: the WRITE of a removal, with or
    without a ``plan`` (:func:`plan_removal`) as :func:`add_file` is."""
    item = find_draft(session, mailbox_id, mid)
    if item is None:
        return DraftOutcome("gone")
    answer = _removal_answer(item, number, change_number)
    if answer is not None:
        return answer
    target = next(a for a in item.attachments if a.attach_number == number)
    mailbox = _mailbox(session, mailbox_id)
    planned = _plan_for(plan, item, mailbox, "removal")
    _make_ordinary(item, planned=planned is not None)
    body = _without_picture(item, number)
    if planned is None:
        item.body = body
        detach_from_draft(session, mailbox, target, touch="always")
    else:
        _detach_planned(session, target, as_stored(planned.mime, planned.cut), body)
    return _as_it_is(item)


# --------------------------------------------------------------------------------------------
# Send
# --------------------------------------------------------------------------------------------


def outgoing_mime(mailbox: Mailbox, item: Item) -> bytes | None:
    """The bytes to submit for a stored draft (EWS ``sending.outgoing_mime``): as stored when they
    still say what the rows say (or cannot be rewritten), else recomposed from the rows. The web
    sends no meeting draft (``relay_meetings=False``)."""
    return outgoing.outgoing_mime(mailbox, item, relay_meetings=False, anew=True)


#: ``raw`` up to its first blank line: the headers, which is all the envelope reads.
#: One cut for the whole server: :func:`pyexchangeserver.content.mime.header_section`.
_header_block = header_section


def envelope_addresses(item: Item, raw: bytes) -> list[str]:
    """The SMTP envelope: the message's To / Cc / Bcc header addresses unioned with the recipient
    rows (the blind ones live only there), each once, the first spelling kept. Only the header
    block is parsed (only the header is needed)."""
    return outgoing.envelope_addresses(item, raw, header_only=True)


def _release_bodies(session: Session, item: Item) -> None:
    """Let go of the draft's stored message and its files' bytes, loaded to compose what is sent
    and not needed again: with a big attachment they are a third of what a send holds at its
    peak. Nothing of ``item`` is changed, so there is nothing to lose."""
    session.flush()
    Item.mime_blob.forget(item)
    for attachment in item.attachments:
        Attachment.content.forget(attachment)


def finalize_for_send(raw: bytes, message_id: str, *, date: str | None = None) -> bytes:
    """The message as it goes on the wire: the compose Message-ID, and a plain-text part before the
    HTML one (``multipart/alternative``) when the body is HTML.

    The Message-ID is a change of the header block (:func:`~pyexchangeserver.content.headeredit.
    edit_headers`): a message with no HTML body part comes out with its body's own bytes and is
    not parsed whole at all, and neither is a signed one, whose text must stay as it was signed. A
    message with one (a web compose always has) is parsed once, to give its body the plain-text part
    if it has none (else it keeps its shape, and its body's own bytes), and written once, under the
    SMTP policy: its line ends are CRLF,
    which is what :func:`~pyexchangeserver.smtp.submission._prepare_for_transmission` wants, so the
    wire message is not parsed and written a second time to make them so.

    The Date a send stamps on a message that has none is written with the Message-ID: the wire
    message is then not copied for the stamp (a copy of the message beside the one just made).
    So is ``date``, the time a draft is sent, in place of the time it was begun on a phone or a Mac
    (:func:`~pyexchangeserver.smtp.submission.date_of_sending`). The release of a scheduled message
    has dated it already.

    The tree does not hold the attachments' base64: the runs of lines
    in a part that is no text are tokens in it (:class:`~pyexchangeserver.content.headerguard.
    SkeletonMessage`), the tree is written, and the lines are put back into what was written, in
    one allocation, with the line ends the policy writes. The bytes are the bytes of the tree with
    its attachments in it. A large file is not three copies of itself while it is done.
    """
    return _finalize([raw], message_id, None, lambda: raw, date=date)[0]


def finalize_from_skeleton(
    raw: bytes, message_id: str, skeleton: Skeleton, *, date: str | None = None
) -> Finalized:
    """:func:`finalize_for_send` of a message whose ``skeleton`` is at hand (the load step's reading
    of it kept it): the message is not parsed at all. The tree is made of the skeleton, the wire
    message is written from it, and the reading of the wire message that every copy is stored from
    is made of the skeleton as it was written (:class:`~pyexchangeserver.outgoing.Finalized`; no
    reading where it cannot be shown to be the reading of those bytes). The attachments are read
    once, by the one parse of the draft."""
    wire, reading = _finalize([raw], message_id, skeleton, lambda: raw, date=date)
    return Finalized(wire, reading)


def finalize_held(
    held: list[bytes], message_id: str, skeleton: Skeleton, *, date: str | None = None
) -> Finalized:
    """:func:`finalize_from_skeleton` of a message that is handed over in a list
    (:func:`~pyexchangeserver.outgoing.prepare_send`'s hand-over): the Send holds it nowhere else,
    and it is not alive while the wire message is written (the stored
    MIME of a draft the web relays was 1.0 x the message at the Send's peak, with the wire message
    and the decoded files, 3.06 x together). What the rewrite reads of the message is its header
    block, once, and then the skeleton; if the attachments cannot be put back (it cannot happen)
    the draft is rewritten whole from the message the skeleton is the text of."""
    wire, reading = _finalize(held, message_id, skeleton, lambda: _message_of(skeleton), date=date)
    return Finalized(wire, reading)


def _message_of(skeleton: Skeleton) -> bytes:
    """The message ``skeleton`` was taken from: its text with each token the lines it stands for,
    which are the lines the parser was given (a run is only taken out when its decoded bytes encode
    back to the very text)."""
    text = skeleton.text.decode("ascii", "surrogateescape")
    return skeleton.runs.expand(text).encode("ascii", "surrogateescape")


def _finalize(
    held: list[bytes],
    message_id: str,
    skeleton: Skeleton | None,
    whole: Callable[[], bytes],
    *,
    date: str | None,
) -> tuple[bytes, MessageReading | None]:
    """The wire message of the message in ``held`` and the reading of it (None where it cannot be
    shown). ``held`` is emptied when there is a tree or a skeleton of the message to write from:
    nothing of it is read then. If the attachments cannot be put back the draft is rewritten whole
    from ``whole()``."""
    try:
        return _finalize_with(held, message_id, skeleton, tokens=True, date=date)
    except RunsError:
        # the attachments could not be put back (it cannot happen): the draft is rewritten whole
        logger.warning("a draft's attachments could not be put back; the draft is rewritten whole")
        return _finalize_with([whole()], message_id, None, tokens=False, date=date)


def _finalize_with(
    held: list[bytes], message_id: str, skeleton: Skeleton | None, *, tokens: bool, date: str | None
) -> tuple[bytes, MessageReading | None]:
    raw = held[0]
    head = parse_bytes(header_section(raw), SMTP_POLICY)
    dated = missing_date(head) if date is None else [("Date", date)]
    ids = _ids_to_write_plain(head)
    marks = _marks_of_delivery(head)
    stamps = [("Message-ID", message_id), *ids, *dated]
    message = html_part = runs = None
    kind = head.get_content_type()
    if kind == "text/html" or (kind.startswith("multipart/") and not protection(kind)):
        # (any other top-level type has no HTML body part to be found, and the text of a signed
        # message is not written again: it would not be what was signed)
        if not tokens:
            message = parse_bytes(raw, SMTP_POLICY)
        elif skeleton is not None:
            message, runs = parse_skeleton(
                skeleton.text, SMTP_POLICY, factory=SkeletonMessage, replay=skeleton.runs
            )
        else:
            message, runs = parse_skeleton(raw, SMTP_POLICY, factory=SkeletonMessage)
        assert isinstance(message, EmailMessage)
        html_part = message.get_body(preferencelist=("html",))
    if message is None or html_part is None or not _needs_plain_text(html_part, message):
        replaced = [*(name for name, _ in stamps), *marks]
        if skeleton is None:
            return edit_headers(raw, remove=replaced, add=stamps), None
        # (the same edit of the skeleton, and the attachments back in their place to the byte)
        held.clear()
        del raw
        written = edit_headers(skeleton.text, remove=replaced, add=stamps)
        wire = skeleton.runs.fill(written, CRLF)
        return wire, MessageReading.of_skeleton(skeleton, written, wire)
    # (the tree holds the message now, or its skeleton does: the message is read no more)
    held.clear()
    del raw
    del message["Message-ID"]
    message["Message-ID"] = message_id
    for name, value in ids:
        message.replace_header(name, value)
    for name in marks:
        del message[name]
    markup = part_text(html_part)
    plain = html_to_text(markup)
    html_part.clear_content()
    html_part.set_content(plain)
    html_part.add_alternative(markup, subtype="html")
    # (last: a single-part message becomes the multipart, and its MIME-Version and Content-Type
    # are written again after the fields it had; the stamp of the send is the last field)
    for name, value in dated:
        del message[name]  # (the one it had, or a Date with nothing in it, which is no Date)
        message[name] = value
    written = message.as_bytes()
    if runs is None:
        return written, None
    wire = runs.fill(written, message.policy.linesep.encode("ascii"))
    if skeleton is None:
        return wire, None
    return wire, MessageReading.of_skeleton(skeleton, written, wire)


def _ids_to_write_plain(head: Message) -> list[tuple[str, str]]:
    """The ids in the header block ``head`` that are encoded words, as they are read. A version up
    to 0.1.7 wrote the long ones so when it composed a draft, and nobody else's mail program looks
    for an id in those. (Only those of the message itself: what is attached to it stays as it came,
    under the signature it may have.)"""
    written = [(name.lower(), text) for name, text in head.raw_items()]
    return [
        (name, str(head[name]))
        for name in ("In-Reply-To", "References")
        if any(found == name.lower() and "=?" in text for found, text in written)
    ]


def _marks_of_delivery(head: Message) -> list[str]:
    """What the servers on its way wrote into the header block ``head`` of a mail that was delivered
    before: one of the user's own that came back from a mailing list, or anybody's, moved to Drafts
    to be sent again. It goes a new way, and no signature of a server fits it any more."""
    names = {name.lower() for name in head}
    return sorted(names & TRACE_HEADERS) if names & {"received", "return-path"} else []


def _needs_plain_text(html_part: MIMEPart, message: EmailMessage) -> bool:
    """Whether ``message`` lacks the plain-text part that goes with its HTML. One that another
    program wrote may have it, and then goes out in the shape it has."""
    return html_part.get_content_type() == "text/html" and not any(
        part is html_part
        for holder in message.walk()
        if holder.get_content_type() == "multipart/alternative"
        for part in holder.walk()
    )


#: What each :class:`outgoing.SendRefused` reason says on the page. ``send_as_denied`` cannot happen
#: here: the smtp gate rewrites, it never refuses.
_REFUSALS = {
    "not_sendable": "This message cannot be sent.",
    "headers_too_long": "The message headers are too long.",
    "send_as_denied": "This message cannot be sent.",
    "no_recipients": "Add at least one recipient.",
}


@dataclass(frozen=True, slots=True)
class SendOutcome:
    #: ``sent``, ``already`` (this compose was sent before), or what ``DraftOutcome`` says
    #: (``held``: it waits for its time).
    status: str
    error: str = ""
    change_number: int | None = None
    #: The rule sends the commit of a Send recorded (a local recipient's forward or reply). The
    #: transaction does not compose them and the route is not given its
    #: session, so they come out here, for :func:`compose_recorded_sends`. Not part of the answer:
    #: neither compared nor shown (each holds the message).
    recorded: tuple[PendingSend, ...] = field(default=(), compare=False, repr=False)
    #: The draft as the save before the Send left it. A refusal hands it to the page, which would
    #: take its own save for somebody else's otherwise. (With ``already`` and ``held``: what there
    #: is of the message.)
    saved: DraftOutcome | None = field(default=None, compare=False, repr=False)


def _limits(config: Config | None) -> HeaderLimits:
    return config.header_limits if config is not None else DEFAULT_LIMITS


def after_save(saved: DraftOutcome) -> SendOutcome | None:
    """The answer of a Send whose save did not end in a draft to send; ``None`` when it did."""
    if saved.status == "ok" and saved.mid is not None:
        return None
    status = "already" if saved.status == "sent" else saved.status
    return SendOutcome(status, saved.error, saved.change_number, saved=saved)


@dataclass(frozen=True, slots=True)
class SendFacts:
    """READ of a Send (:func:`read_send`): plain values, no ORM object.

    ``outcome`` is the answer when the draft is not there to send: ``already`` when its Sent copy
    is, else ``gone``. Else ``snapshot`` is the draft as it is now, ``identity`` who the caller is
    for the send-identity gate and ``message_id`` the Message-ID the compose gives the message."""

    outcome: SendOutcome | None = None
    snapshot: DraftSnapshot | None = None
    identity: CallerIdentity | None = None
    message_id: str = ""
    #: What the routes read instead of the snapshot: the draft's id and about what the message
    #: weighs (from the columns' lengths), for :func:`load_send`, which reads the draft once the
    #: Send holds its large-message slot.
    draft_id: int | None = None
    size: int = 0


@dataclass(slots=True)
class PreparedWebSend:
    """A draft made ready to send by :func:`prepare_web_send`: plain data, and the facts it was
    made under, which :func:`commit_web_send` looks at again (``mid`` and ``change_number`` of the
    draft, the caller's ``identity``, the ``message_id``).

    ``refusal`` is the words of why it cannot be sent (nothing else is set then). Else
    ``submission`` is the message ready: the wire bytes, the envelope and the reading of the wire
    copy that every copy stored is made from. ``blind`` is the ``(address, display name)`` of each
    Bcc row of the draft, which the Sent copy keeps.

    The commit takes ``submission`` out of this object once it has stored it
    (:func:`_commit_web_send`), which the route and the worker's call both hold until the request
    ends: the wire message and the decoded files of its reading (1.8 x the message of a forward of
    photos) must not be alive while the original of a reply or a forward is marked answered, which
    costs twice that row's MIME in SQLite's memory."""

    mid: int
    change_number: int
    identity: CallerIdentity
    message_id: str
    refusal: str | None = None
    submission: PreparedSubmission | None = None
    blind: tuple[tuple[str, str], ...] = ()


def read_send(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    mid: int,
    *,
    snapshot: bool = True,
    limits: HeaderLimits | None = None,
) -> SendFacts:
    """READ of a Send, after its save: the draft ``mid`` as a snapshot, and who the caller is. A
    draft that is not there is ``already`` if the Sent copy is (a second Send of the same compose,
    or a first one that finished meanwhile) and ``gone`` if not, as a save says. A read-only
    session is enough.

    ``snapshot`` False is how the routes read: the draft is only weighed (``SendFacts.size``, from
    its columns' lengths), and :func:`load_send` reads it once the Send holds its large-message
    slot. A Send waiting for one held the draft's MIME and every file (about twice the draft in
    memory) before. The draft is read without its files when the Send relays its stored MIME
    (:func:`~pyexchangeserver.outgoing.read_draft_for_send`)."""
    item = find_draft(session, mailbox_id, mid)
    if item is None:
        return SendFacts(outcome=_not_there(session, mailbox_id, user_id, data, mid))
    message_id = message_id_for(session, data.compose_id, item)
    user = session.get(User, user_id)
    assert user is not None
    identity = read_caller_identity(session, user)
    if not snapshot:
        return SendFacts(
            identity=identity,
            message_id=message_id,
            draft_id=item.id,
            size=outgoing.draft_sizes(session, item.id).wire(),
        )
    return SendFacts(
        snapshot=outgoing.read_draft_for_send(
            session, item, relay_meetings=False, limits=limits, keep_skeleton=True, anew=True
        ),
        identity=identity,
        message_id=message_id,
    )


def _not_there(
    session: Session, mailbox_id: int, user_id: int, data: DraftData, mid: int
) -> SendOutcome:
    """The answer to a Send that finds its draft gone since it was saved."""
    left = answered_before(session, mailbox_id, user_id, data, mid)
    outcome = after_save(left or DraftOutcome("gone"))
    assert outcome is not None
    return outcome


def load_send(
    _factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    mailbox_id: int,
    facts: SendFacts,
    slot: LargeMessageSlot,
    limits: HeaderLimits | None = None,
) -> SendFacts:
    """LOAD of a Send as the routes run it (``DbWork.settle``: no session is open when this starts,
    and none across the parse): the Send holds its large-message slot in ``slot``, which the route
    holds until the commit is over, and only then reads the draft, in short read transactions of its
    own (:func:`~pyexchangeserver.outgoing.load_draft_for_send`).

    The route has waited for the slot, on the event loop, before it asked for this step
    (``await slot.take_on_the_loop(facts.size)``, with no DbWork thread, session or transaction
    held while it waits); a caller that has not (a test, a script) has it taken here,
    waiting in its own thread, before the write transaction, which is where waiting is allowed.

    A draft that has gone meanwhile is the answer it would have been in the read: ``already`` if
    the Sent copy is there, else ``gone``. One that changed is read as it is, and the commit checks
    its change number as ever."""
    assert facts.draft_id is not None and facts.snapshot is None
    if not slot.taken:
        slot.take(facts.size, wait=True)
    loaded = outgoing.load_draft_for_send(
        read_factory,
        facts.draft_id,
        relay_meetings=False,
        limits=limits,
        keep_skeleton=True,
        anew=True,
    )
    if loaded is None:
        with read_factory() as session:
            sent = (
                _by_message_id(session, mailbox_id, facts.message_id, SpecialFolder.SENT)
                is not None
            )
        return replace(facts, outcome=SendOutcome("already" if sent else "gone"), draft_id=None)
    return replace(facts, snapshot=loaded[0], draft_id=None)


def _prepare_send(
    snapshot: DraftSnapshot, identity: CallerIdentity, message_id: str, header_limits: HeaderLimits
) -> PreparedWebSend:
    """The message to send for the draft ``snapshot``, with no session: the bytes the rows say, the
    header limits, the send-identity gate, the plain-text part and the compose Message-ID, the
    envelope (the rows and the headers), then the wire message and the reading of it."""
    draft = outgoing.draft_from_snapshot(snapshot)
    date = date_of_sending()
    try:
        prepared = outgoing.prepare_send(
            draft.folder.mailbox,
            draft,
            header_limits=header_limits,
            # The EAS / SMTP gate REWRITES a From the user may not use (EWS refuses).
            identity_gate=lambda raw: gate_send_identity(identity, raw),
            relay_meetings=False,
            header_only=True,
            finalize=lambda raw, skeleton=None: (
                finalize_for_send(raw, message_id, date=date)
                if skeleton is None
                else finalize_held(raw, message_id, skeleton, date=date)
            ),
            files_read=snapshot.files_read,
            decision=snapshot.decision,
            keep_skeleton=True,
            # (the snapshot is held by the route's facts until the send is prepared: its files are
            # let go of as soon as they are in the message composed from them)
            spend=lambda: outgoing.let_go_of_bodies(snapshot, draft),
        )
    except outgoing.SendRefused as refused:
        return PreparedWebSend(
            snapshot.mid,
            snapshot.change_number,
            identity,
            message_id,
            refusal=_REFUSALS[refused.reason],
        )
    raw = prepared.take_raw()
    sender = aligned_envelope_sender(identity, raw)
    # (the wire message goes in in a list that is emptied as it is taken: this frame does not hold
    # it, and the preparation lets go of it when the copy it makes of it exists)
    handed = [raw]
    del raw
    return PreparedWebSend(
        snapshot.mid,
        snapshot.change_number,
        identity,
        message_id,
        submission=prepare_submission(
            handed.pop(),
            sender=sender,
            recipients=prepared.recipients,
            reading=prepared.reading,
        ),
        blind=tuple(
            (r.email_address, r.display_name)
            for r in snapshot.recipients
            if r.recipient_type == RecipientType.BCC
        ),
    )


def prepare_web_send(facts: SendFacts, header_limits: HeaderLimits) -> PreparedWebSend:
    """COMPUTE of a Send, with no session: :func:`_prepare_send` of the snapshot ``facts`` holds.

    The Send's large-message slot is held by now (:func:`load_send` took it into the route's handle,
    before the draft was read)."""
    snapshot, identity = facts.snapshot, facts.identity
    assert snapshot is not None and identity is not None
    return _prepare_send(snapshot, identity, facts.message_id, header_limits)


def commit_web_send(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    prepared: PreparedWebSend,
    *,
    config: Config | None = None,
    slot: LargeMessageSlot | None = None,
) -> SendOutcome:
    """WRITE of a Send: the checks again, then the prepared rows.

    In this order: a draft that is not there is ``already`` if its Sent copy is, else ``gone``
    (never mail twice: the transaction that sends a draft deletes it, which is what makes a double
    press safe); then what the message was prepared under is looked at again with the same cheap
    reads, and a draft whose change number moved (edited in another tab) or a caller whose
    addresses did is prepared again here, from the draft as it is, which is what a Send always did.
    Then the send is stored (``commit_submission``), the Sent copy filed from the wire bytes and
    their reading with the draft's Bcc rows kept, the original of a reply or forward marked, and the
    draft deleted.

    A local recipient's rule that forwards or replies is only RECORDED
    by the delivery this makes, as an outbound row in the state ``composing``: nothing is composed
    inside the transaction. The sends it recorded come out in the outcome (``recorded``, of a Send
    that was made) for the route to compose once this transaction has committed
    (:func:`compose_recorded_sends`, which :meth:`DbWork.settle` runs); they are taken off the
    session here, because the session is closed with the transaction and the route is never given
    it. A Send whose transaction does not commit is never given them: its rows, the recorded sends
    included, are rolled back with it, and the exception is the route's answer.

    ``slot`` is the handle the preparation took its large-message slot into: the thread that
    commits counts as inside it, so that a message prepared again inside the transaction (``moved``
    below) does not look for a second slot beside the one its Send holds."""
    with slot.admitting() if slot is not None else nullcontext():
        return _commit_web_send(session, mailbox_id, user_id, data, prepared, config)


def _commit_web_send(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    prepared: PreparedWebSend,
    config: Config | None,
) -> SendOutcome:
    mailbox = _mailbox(session, mailbox_id)
    item = find_draft(session, mailbox_id, prepared.mid)
    if item is None:
        return _not_there(session, mailbox_id, user_id, data, prepared.mid)
    message_id = message_id_for(session, data.compose_id, item)
    user = session.get(User, user_id)
    assert user is not None
    identity = read_caller_identity(session, user)
    moved = []
    if item.change_number != prepared.change_number:
        moved.append("the draft")
    if identity != prepared.identity:
        moved.append("the caller's addresses")
    if message_id != prepared.message_id:
        moved.append("the Message-ID it goes out with")
    if moved:
        # The one case in which the heavy work still runs inside the transaction, for a message
        # that was prepared: worth a line. Nothing waits for a slot here.
        logger.info(
            "a web Send is prepared again inside its transaction: %s changed since it was read",
            " and ".join(moved),
        )
        with large_message_slot(outgoing.draft_sizes(session, item.id).wire(), wait=False):
            snapshot = outgoing.read_draft_for_send(
                session,
                item,
                relay_meetings=False,
                limits=_limits(config),
                keep_skeleton=True,
                anew=True,
            )
            prepared = _prepare_send(snapshot, identity, message_id, _limits(config))
        _release_bodies(session, item)
    if prepared.refusal is not None:
        return SendOutcome("invalid", prepared.refusal)
    ready, prepared.submission = prepared.submission, None
    assert ready is not None
    if ready.wire_reading is None:  # (it could not be read in advance: once, for every copy)
        ready = replace(ready, wire_reading=prepare_delivery(ready.wire_mime, mime=ready.wire))
    commit_submission(session, mailbox, ready, save_to_sent=False)
    file_sent_copy(
        session,
        mailbox,  # the web never sends on behalf of another mailbox
        ready.wire_mime,
        blind=prepared.blind,
        config=config,
        prepared=ready.wire_reading,
    )
    del ready  # (the rows are written: nothing reads the wire message or its reading again)
    verb, original = _answered(session, item)
    if verb in _VERBS.values() and original is not None:
        record_verb(session, original, verb)
    delete_item(session, item)
    return SendOutcome("sent", recorded=tuple(take_pending_sends(session)))


def compose_recorded_sends(
    factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    sends: Sequence[PendingSend],
    slot: LargeMessageSlot,
    config: Config | None,
) -> None:
    """SETTLE of a Send: compose and queue the rule sends its commit recorded (``sends``, the
    ``recorded`` of its outcome), outside any write transaction. :meth:`DbWork.settle` runs this
    after the write that committed the Send has returned, on a thread of the web's executor.

    The thread counts as inside the Send's large-message slot (``slot.admitting``) while it
    composes: a large Send holds the slot until its request ends, so a forward of it passes under
    it instead of waiting for the slot its own Send holds. A small Send holds none, and a forward
    of it that is large takes one of its own, waiting for it here, in this thread, with nothing
    locked. The work is :func:`~pyexchangeserver.pendingsend.compose_sends`, the code every other
    caller of a delivery uses: each row claimed once, composed from the bytes the delivery held,
    and filled in a short transaction of its own. It never raises, whatever goes wrong with a row
    is that row's (the relay finds it, or it ends ``failed``), and nothing it does changes the
    Send, which has committed."""
    with slot.admitting():
        compose_sends(factory, sends, config=config, reader=read_factory)


def send_draft(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    *,
    mid: int | None,
    change_number: int | None,
    force: bool = False,
    config: Config | None = None,
) -> SendOutcome:
    """Save what the page holds, then send the draft as it is now (the EWS SendItem sequence).

    Every phase of the save and of the send (read, compute, write) in line on ``session``, for a
    caller that is in its own transaction, so nothing here waits for a large-message slot. The
    routes run them one after the other with only the writes inside a write transaction, and
    compose the rule sends the commit recorded after it (``compose_routes``). Here the caller
    commits the session and then composes them: ``pendingsend.compose_pending_sends`` finds them on
    it."""
    left = answered_before(session, mailbox_id, user_id, data, mid)
    stop = after_save(left) if left is not None else None
    if stop is not None:
        return stop
    if not data.recipients:
        return SendOutcome("invalid", "Add at least one recipient.")
    saved = save_draft(
        session,
        mailbox_id,
        user_id,
        data,
        mid=mid,
        change_number=change_number,
        force=force,
        config=config,
        sending=True,
    )
    stop = after_save(saved)
    if stop is not None:
        return stop
    assert saved.mid is not None
    facts = read_send(session, mailbox_id, user_id, data, saved.mid, snapshot=False)
    if facts.outcome is not None:
        return facts.outcome
    assert facts.draft_id is not None
    with large_message_slot(facts.size, wait=False):
        item = session.get(Item, facts.draft_id)
        assert item is not None  # (read in this transaction a moment ago)
        facts = replace(
            facts,
            snapshot=outgoing.read_draft_for_send(
                session,
                item,
                relay_meetings=False,
                limits=_limits(config),
                keep_skeleton=True,
                anew=True,
            ),
            draft_id=None,
        )
        prepared = prepare_web_send(facts, _limits(config))
        del facts
        if prepared.refusal is not None:
            return SendOutcome("invalid", prepared.refusal)
        outcome = commit_web_send(session, mailbox_id, user_id, data, prepared, config=config)
    # The caller commits this session, so it is the one that composes what the delivery recorded:
    # the notes the commit took off the session for a route are put back (``compose_pending_sends``
    # finds them, as it does after any delivery).
    note_pending_sends(session, outcome.recorded)
    return outcome
