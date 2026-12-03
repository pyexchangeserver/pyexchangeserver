"""Delivery-time inbox-rule evaluation ([MS-OXORULE] over EWS-written rules).

The [MS-OXWSRULES] write path (UpdateInboxRules) lowers each rule's supported
conditions into ONE AQS query *string* stored at ``conditions_json
["predicate"]``; this engine recompiles that string per evaluation via
:func:`~pyexchangeserver.ews.aqs.parse_query_string` (the one public
string→Node entry point) → :func:`~pyexchangeserver.ews.aqs.compile_predicate`.
Lambda-bearing ``Node``/``Term`` trees are never serialized — the string is the
only stored form. The first-cut matcher set is from-contains / subject-contains
/ body-contains / sent-to (To) / cc — exactly the fields ``ews.aqs`` already
evaluates against a stored :class:`~pyexchangeserver.store.Item`; no new
matcher primitives.

Actions execute over the proven store mutators (``move_item`` / ``copy_item`` /
``update_item(is_read=True)`` / ``set_categories``; Delete is a move to Deleted Items).
**Pinned ordering (change-number correctness):** MarkAsRead applies BEFORE any
Move/Copy regardless of the stored ``actions_json`` order — stored order is
kept only for the Get round-trip — so ``move_item``'s stamp is the LAST change
number (``added_to_folder_cn == change_number``) and a delta scan of the
destination reads one Add, not Add+Change.

Loop safety and isolation live at the ONE call site
(:func:`pyexchangeserver.delivery.deliver`): the call sits inside the
``hooks and into_inbox`` gate (secondary/server-generated deliveries carry
``hooks=False`` and never run rules) in its OWN independent SAVEPOINT,
separate from the OOF/fan-out savepoint. This module never imports ``eas/``
(importing :mod:`pyexchangeserver.smtp.submission`, :mod:`pyexchangeserver.
compose`, and :mod:`pyexchangeserver.content.mime` is fine — none of them
reach into ``eas/``). This constrains where a helper this module needs can
live: the byte-preserving RFC 5322 header-block primitives the redirect
action's ``Auto-Submitted`` stamp shares with :mod:`pyexchangeserver.smtp.
inbound`'s ``Authentication-Results`` stripping (see :func:`_redirect_item`
and the "byte-preserving header helpers" comment above
:func:`_strip_header_group`) could not simply be imported from
``smtp/inbound.py`` — that module imports ``eas.notify`` (the Ping
notification bus) at module scope, so any import from it would drag ``eas/``
in transitively. Rather than fork those primitives to dodge that, they live
in :mod:`pyexchangeserver.content.headers`, a leaf module with no subsystem
import of its own, so both sides can depend on the one shared implementation
without this module's "never imports ``eas/``" promise being at risk.

**Recorded here, composed after the commit:** the three actions
that send (forward, redirect, reply) used to compose their message and submit it inside the
delivery's write transaction, holding the database's one write lock for the whole composition. The
engine now makes only the DECISIONS in the transaction, against the same state and in the same
order as ever (which rules match, MarkAsRead first, Move/Copy/Delete, ``is_stop``, the
auto-generated guards, the recipients, the SRS cases and their log lines), and RECORDS the send:
a ``composing`` outbound row, and the :class:`~pyexchangeserver.pendingsend.PendingSend` that
holds the bytes the delivery still has. The message is composed by :func:`compose_pending` (below)
after the delivery commits, outside the lock; see :mod:`pyexchangeserver.pendingsend` for who
composes it and for what happens to a row nobody composed. Where the text below speaks of a send
as made or submitted "inside" the transaction it describes the code before that item; what a
recipient is sent, and what the loop guards stop, are unchanged.

**Forward / forwardAsAttachment:** these two actions resend the
delivered message FROM the mailbox owner (``mailbox.owner.primary_address``)
— SPF/DKIM-aligned as our own domain, so no SRS is needed — via
:func:`pyexchangeserver.smtp.submission.submit`'s two halves, and run LAST, after any
move/copy/categorize (a Delete action still short-circuits first — a deleted
item is not forwarded). Loop safety is layered independently of the
``hooks``/savepoint gate above (which only stops a SECONDARY delivery from
running rules AT ALL):

#. a delivered message that is itself auto-generated (``Auto-Submitted``
   other than ``no``, a structural [RFC 3464] delivery-status notification —
   any ``multipart/report``, regardless of whether the generating MTA also
   stamped ``Auto-Submitted``, which [RFC 3464] §2.1 only SHOULD-recommends —
   or a null Return-Path) is never forwarded (:func:`_is_auto_generated` —
   mirrors three of the six guards of :func:`pyexchangeserver.oof.
   _suppresses_auto_reply` (its guards (1), (2) and (4): Auto-Submitted,
   multipart/report, null Return-Path), deliberately narrower than its full
   RFC 3834 chain: a rule-driven forward is a deliberate user action, not an
   autoresponder, so bulk/list/precedence mail still forwards);
#. the resolved recipient set drops the mailbox owner (self-loop) and the
   original sender (reflect-back), canonicalized via ``user_by_address`` —
   primary OR alias, case-folded, never raw string equality
   (:func:`_resolve_forward_recipients`); an empty resolved set forwards
   nothing;
#. the forward is submitted with ``local_delivery_hooks=False`` (and
   ``save_to_sent=False``) so a LOCAL target's own rule engine never re-enters
   on it — a rule-forward can never cascade into another rule-forward.

The outgoing forward is stamped ``Auto-Submitted: auto-forwarded``.

**Redirect (SRS):** unlike forward, ``RedirectToRecipients`` resends the
ORIGINAL message bytes verbatim — From/headers/body untouched (so the
original sender's DKIM signature, if any, survives, letting DMARC still pass
downstream) — with only an ``Auto-Submitted: auto-forwarded`` header added.
"Verbatim" is a BYTE-level guarantee, not a semantic one:
:func:`_stamp_auto_submitted` (see the byte-preserving-header-helpers block
below) removes/prepends that one header without parsing or re-serializing
anything else — a parse+``as_bytes()`` round trip refolds headers and
re-encodes the body under whichever policy performs it, which silently
breaks a DKIM signature signed with ``simple`` canonicalization, or over any
8-bit (non-ASCII) header/body, even though ``relaxed``/pure-ASCII mail
happens to survive a round trip by coincidence — 8-bit mail is the common
case, so byte-preservation is load-bearing, not cosmetic. Because the From is
NOT rewritten to the owner, the envelope MAIL FROM is instead rewritten via
:func:`pyexchangeserver.smtp.srs.srs_forward` to an address at
``config.srs_domain`` that decodes (:func:`~pyexchangeserver.smtp.
srs.srs_reverse`) back to the original sender, so a downstream bounce comes
back to us — SPF-aligned — instead of relaying straight to (and likely
bouncing/junking against) the original sender's mail system. A stored
originator address :func:`~pyexchangeserver.smtp.srs.srs_forward` cannot
rewrite (no ``@`` at all — a malformed/legacy stored value) is likewise a
defensive, logged skip of just the redirect action, same posture as the
SRS-not-configured case below: :func:`~pyexchangeserver.smtp.srs.
srs_forward` raising ``SrsMalformed`` must never propagate out of
:func:`_redirect_item` into :func:`maybe_apply_rules`'s caller, whose
SAVEPOINT would otherwise roll back every action every rule already applied
to this delivery over one unrewritable address. A message with no (or a
since-broken) original DKIM signature still loses BOTH SPF and DKIM
alignment at our hop, which is where an ARC seal (RFC 8617) comes in:
:func:`_redirect_item` also has the send ARC-sealed — an ARC set derived from OUR
OWN inbound ``Authentication-Results`` verdict (which cannot be
sender-forged) — over the resent message, letting a downstream receiver
trust our "SPF/DKIM/DMARC passed when we received it" assessment even though
it can't recompute that itself. See :func:`_redirect_item`. Redirect requires
a config-carrying delivery (:func:`maybe_apply_rules`'s ``config`` parameter,
threaded from :func:`pyexchangeserver.delivery.deliver`); the write path
(``ews/operations/updateinboxrules.py``) already gates admission on SRS being
configured, so a config-less or SRS-less delivery hitting a stored redirect
action is a defensive, should-rarely-fire skip (logged), not silent
misdelivery. ARC sealing itself is independently gated (see
:func:`pyexchangeserver.smtp.submission._arc_seal`) and byte-identical no-op
when DKIM/authserv_id aren't configured for outbound sealing.

**ServerReplyWithMessage (the bounce/autoresponder action):** composes a
brand-new message FROM the mailbox owner (SPF/DKIM-aligned, like forward — no
SRS needed) whose subject/body come from a stored reply-TEMPLATE
:class:`~pyexchangeserver.store.Item` the rule names by ``t:ItemIdType``
(resolved via :func:`pyexchangeserver.ews.items.item_for_item_id`, scoped to
THIS mailbox). Unlike forward, this is a genuine autoresponder — an
unsolicited new message TO the sender rather than a resend of the delivered
one — so it reuses the FULL six-guard [RFC 3834] chain
(:func:`pyexchangeserver.oof._suppresses_auto_reply`, imported directly: no
cycle results, since :mod:`pyexchangeserver.delivery`'s imports of both this
module and :mod:`pyexchangeserver.oof` are already function-local/lazy, so
neither module's top-level import chain ever loops back here) rather than
forward's narrower two-guard :func:`_is_auto_generated`. Also never replies to
self (sender resolving to the mailbox owner) and defensively skips — logged,
no reply sent — when the template id does not resolve or the template has
neither subject nor body, the same "an accepted-then-broken rule must still
round-trip but never silently misfire" posture as redirect's SRS-not-configured
skip. See :func:`_reply_with_template_item`. No per-sender dedup ledger this
first cut (deliberately not done): a sender who emails N times
draws N template replies, one per rule match — the loop guards above are the
only backstop, closer to Exchange's per-message OP_REPLY firing than OOF's
reply-once-per-activation ledger.

Declined (a deliberate limit):
importance/sensitivity predicates (no per-item Importance is stored). A
stored rule carrying an unsupported condition ALONGSIDE at least one
supported one still round-trips verbatim through Get/Update, with the
unsupported term simply absent from the predicate string and not evaluated
here (a recorded, deliberately-not-closed gap — see
``ews/operations/updateinboxrules.py``'s "partial-lowering" docstring
section for why). A rule whose conditions were ALL unsupported (nothing
lowered) is a different case: the write path rejects it outright
(``ErrorInvalidRule``), and :func:`compile_rule_predicate` fails closed
(never-match, not match-all) for any such row that predates that guard —
see its own docstring. ``t:Exceptions`` is handled differently again: it is
ALWAYS admitted at write time, at any size, for round-trip fidelity — never
rejected — and :func:`compile_rule_predicate`'s never-match guard against a
non-empty ``exceptions_xml`` is not a legacy-row backstop but the permanent,
sole protection against it silently misfiring, applied on every evaluation.
"""

from __future__ import annotations

import html
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any, cast
from xml.etree.ElementTree import ParseError, fromstring

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..compose import AttachedFiles
from ..config import Config
from ..content.headerguard import (
    COMPAT32_POLICY,
    DEFAULT_POLICY,
    RunsError,
    SkeletonMessage,
    parse_bytes,
    parse_headers,
    parse_skeleton,
)
from ..content.headers import (
    group_header_lines,
    header_block_bounds,
    header_group_name,
    split_header_lines,
)
from ..content.mime import ParsedMessage, fit_addresses, header_section, parse_message
from ..ews.aqs import compile_predicate, parse_query_string
from ..ews.items import encode_item_id, item_for_item_id
from ..oof import _suppresses_auto_reply
from ..pendingsend import (
    ComposeSpec,
    HeldAttachment,
    HeldFacts,
    HeldTemplate,
    PendingAction,
    PendingSend,
    record_pending_send,
)
from ..smtp.srs import SrsMalformed, srs_forward
from ..store import (
    Folder,
    InboxRule,
    Item,
    Mailbox,
    RecipientType,
    SpecialFolder,
    user_by_address,
)
from ..store.service import copy_item, folder_by_role, move_item, set_categories, update_item
from .safeguards import permitted_recipients


def template_ref(mailbox_id: int, mid: int) -> str:
    """The stored reference of a reply template: the EWS item id, the form
    ``ServerReplyWithMessage`` carries and :func:`_reply_with_template_item` resolves. The one place
    outside ``ews/`` that makes one, so the webmail editor (which may not import ``ews``) goes
    through here."""
    return encode_item_id(mailbox_id, mid)


def template_item(session: Session, mailbox: Mailbox, reference: str) -> Item | None:
    """The item a stored reply-template reference names, in this mailbox only, or ``None``."""
    return item_for_item_id(session, mailbox, reference)


logger = logging.getLogger(__name__)


def _has_element_children(xml_text: object) -> bool:
    """Whether a verbatim-captured t:Conditions/t:Exceptions blob (see
    ``ews/operations/updateinboxrules.py``'s ``_verbatim_xml``) has at least
    one child element.

    Mirrors the write path's own "had children" discriminator
    (``updateinboxrules._apply_rule_element``'s ``len(conditions) > 0``
    guard), applied here to a STORED envelope instead of the live request —
    so a row written before that write-path guard existed, or written
    directly into the store bypassing EWS entirely (the layer-2 regression
    test in ``tests/rules/test_delivery_rules.py`` does exactly that), is caught
    too, not just newly-created rules.

    An empty/whitespace-only blob (no ``t:Conditions``/``t:Exceptions`` was
    ever sent — ``_verbatim_xml(None) == ""``) returns ``False`` without
    parsing anything: that is the legitimate "no conditions at all" case,
    never the case this helper needs to flag. A NON-empty blob that fails to
    parse is different: ``conditions_json`` is server-written, so unparseable
    text here means the row is corrupted, not that "no conditions were
    specified" (that state already stores ``""`` and never reaches the
    parser). Rather than falling back to the dangerous match-all reading on a
    state this function cannot make sense of, a parse failure is
    conservatively treated as "has children" (``True``) — fail CLOSED, never
    fail open into universal-match.
    """
    text = xml_text.strip() if isinstance(xml_text, str) else ""
    if not text:
        return False
    try:
        element = fromstring(text)
    except ParseError:
        return True
    return len(element) > 0


def compile_rule_predicate(
    conditions_envelope: Mapping[str, Any], *, rule_id: str = ""
) -> Callable[[Item], bool]:
    """Recompile a stored rule's predicate string into a per-item test.

    Reads the AQS query string at ``conditions_envelope["predicate"]`` and
    drives ``parse_query_string`` → ``compile_predicate`` — UNLESS one of two
    independent guards below fires first, in which case this returns a
    predicate that matches NOTHING instead. The two guards protect two
    DIFFERENTLY-SHAPED risks and are handled at two different layers on
    purpose — see ``ews/operations/updateinboxrules.py``'s module docstring
    ("Condition accept-then-widen guard") for the full write-side reasoning;
    this docstring only covers the evaluation-time half:

    * ``conditions_xml`` has at least one element child
      (:func:`_has_element_children`) but ``predicate`` is empty — every
      RulePredicate child the user wrote was unsupported and none of them
      lowered. The write path (``updateinboxrules._apply_rule_element``)
      ALSO refuses to admit this shape going forward (a typed
      ``ErrorInvalidRule``, because leaving the user with a silently
      match-all rule is worse than telling them immediately their rule
      cannot be honoured) — this guard exists here purely as a backstop for
      a row written before that admission check existed, or written
      directly into the store, bypassing it.
    * ``exceptions_xml`` has at least one element child — nothing under
      ``t:Exceptions`` is EVER lowered or evaluated, by design (see
      :func:`_predicate_query`'s docstring). Unlike the Conditions guard
      above, this one is NOT a backstop for something the write path also
      rejects: the write path deliberately admits and byte-faithfully
      round-trips ANY ``t:Exceptions``, at any size, ALWAYS — this
      never-match guard is the SOLE and SUFFICIENT protection for that
      case, applied to every stored rule with a non-empty ``exceptions_xml``,
      not just legacy/bypassing rows. That split is intentional: once this
      guard exists, a rule with unevaluated exceptions is INERT (it simply
      never fires) rather than over-broad, which is a safe enough failure
      mode that admission does not need to also refuse it — refusing it
      would only cost the user's rule its Get/Update round-trip fidelity for
      no additional safety.

    Either case logs a warning naming ``rule_id`` so an operator can find and
    fix/delete the offending row.

    This is deliberately NOT the same rule as "no conditions were ever
    specified": a truly absent/empty ``t:Conditions`` (``conditions_xml ==
    ""``) still parses to MATCH-ALL, same as always — a rule with no
    conditions at all is legitimately unconditional ([MS-OXWSRULES]: no
    Conditions means unconditional), and that reading is preserved. It is
    also NOT the same as PARTIAL lowering (some Conditions children
    supported, some not): a partially-lowered rule has a NON-empty
    predicate (the supported children DID lower to something), so
    ``not text`` is false and the first guard above never triggers — such a
    rule falls through to normal evaluation on its (narrower-than-intended)
    predicate. That is a recorded, OPEN residual risk, not something this
    function closes: the rule can still fire on a superset of the messages
    the user's full, unlowered condition set would have matched (see the
    write-side module docstring's "partial-lowering case" section for why
    that is not fixed here either).

    Never raises: ``parse_query_string`` degrades malformed text to a
    match-all-safe tree, and :func:`_has_element_children` never raises on
    malformed stored XML either (see its own docstring).
    """
    predicate = conditions_envelope.get("predicate", "")
    text = predicate if isinstance(predicate, str) else ""

    if not text and _has_element_children(conditions_envelope.get("conditions_xml")):
        logger.warning(
            "rule %s: t:Conditions had children but none lowered to a "
            "predicate — treating as NEVER-MATCH, not match-all (a row "
            "written before, or bypassing, the write-path admission guard "
            "that now refuses this shape outright)",
            rule_id or "<unknown>",
        )
        return lambda _item: False

    if _has_element_children(conditions_envelope.get("exceptions_xml")):
        logger.warning(
            "rule %s: t:Exceptions has children but this engine never "
            "evaluates them — treating as NEVER-MATCH (inert, not "
            "over-broad) rather than silently ignoring the exceptions; "
            "t:Exceptions is admitted at write time BY DESIGN for Get/Update "
            "round-trip fidelity, so this check is the sole guard against it "
            "misfiring, not a backstop for a write-path rejection",
            rule_id or "<unknown>",
        )
        return lambda _item: False

    return compile_predicate(parse_query_string(text))


def _rule_folder(session: Session, mailbox: Mailbox, fid: Any) -> Folder:
    """Resolve a rule action's target folder fid WITHIN the recipient mailbox.

    The query is mailbox-scoped, so a foreign mailbox's fid can never resolve
    (cross-mailbox rule targets are out; ``move_item``/``copy_item`` would
    raise on one anyway — never suppressed). A missing target (a since-deleted
    folder) raises: the caller's rules savepoint rolls this rule's writes back
    rather than silently mis-filing the item.
    """
    folder = session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.fid == int(fid))
    )
    if folder is None:
        raise LookupError(f"rule action target folder fid={fid} not in mailbox {mailbox.id}")
    return folder


def _is_auto_generated(raw_mime: bytes) -> bool:
    """Whether ``raw_mime`` is itself auto-generated mail a forward must skip.

    True means *do not forward*: an ``Auto-Submitted`` value other than ``no``
    ([RFC 3834] §5), a structural [RFC 3464] delivery-status notification (any
    ``multipart/report`` — see below), or a null Return-Path (``<>``, a
    bounce/automated envelope, [RFC 3834] §2) — three of the guards
    :func:`pyexchangeserver.oof._suppresses_auto_reply` applies as its guards
    (1), (2) and (4). Deliberately narrower than that full six-guard chain: a
    rule-driven forward is a deliberate user action (not an autoresponder), so
    bulk/list/Precedence mail is still eligible to forward — only mail that is
    provably machine-generated or a bounce is skipped, to break an
    auto-forward <-> auto-reply/auto-forward loop.

    **Why the ``multipart/report`` guard exists (the bounce-loop defect this
    fixes):** ``Auto-Submitted`` alone is not sufficient to catch a bounce.
    [RFC 3464] §2.1 only SHOULD-recommends a DSN carry ``Auto-Submitted``
    (not a MUST), and real-world MTAs routinely omit it. Before this guard, a
    DSN missing that header sailed straight through the first check and got
    forwarded — forward our own bounce and it bounces again, forward THAT and
    it bounces again: an unbounded bounce<->forward loop, structurally
    identical to the auto-reply loop the ``Auto-Submitted`` guard already
    breaks. :mod:`pyexchangeserver.smtp.dsn` (:func:`~pyexchangeserver.smtp.
    dsn.build_dsn`) already recognises a DSN this exact structural way for its
    own bounce-of-a-bounce suppression (``multipart/report``, with no
    ``report-type`` narrowing), and :func:`pyexchangeserver.oof.
    _suppresses_auto_reply` reuses the identical shape as ITS guard (2); this
    reuses it a third time rather than inventing a differently-scoped DSN
    test that could silently drift from either of the other two.

    **The Return-Path guard is live on the inbound-delivery path.** The SMTP server that makes
    final delivery writes the envelope reverse-path into the message as ``Return-Path`` ([RFC 5321]
    §4.4, :func:`pyexchangeserver.smtp.inbound.stamp_return_path`) -- ``<>`` for a bounce or any
    other automatic notification -- after removing any such header the sender supplied, so the
    ``<>`` read here is the envelope's own word. Before that stamp existed nothing wrote one into
    stored mail and this guard never fired: a simple MTA's bounce (no ``Auto-Submitted``, no
    ``multipart/report``) was forwarded like any other message. A message with no ``Return-Path``
    at all (a copy filed over EWS or by a local submission, which no SMTP server received)
    still passes: only a literal ``<>`` triggers it.

    The three things it looks at are in the HEADER BLOCK (the top-level content type is a header
    too), so that is all it reads, as :func:`pyexchangeserver.oof._suppresses_auto_reply` does: it
    runs inside the delivery's write transaction, where a parse of the whole message (megabytes of
    photos decoded for three headers) would hold the database's one write lock for as long as it
    took.
    """
    message = parse_headers(header_section(raw_mime), COMPAT32_POLICY)
    auto_submitted = message.get("Auto-Submitted")
    if auto_submitted is not None and auto_submitted.strip().lower() != "no":
        return True
    if message.get_content_type() == "multipart/report":
        return True
    return_path = message.get("Return-Path")
    return return_path is not None and return_path.strip() == "<>"


def _original_sender_address(item: Item) -> str | None:
    """The delivered item's From/originator address (``Recipient`` ORIG row)."""
    for recipient in item.recipients:
        if recipient.recipient_type == RecipientType.ORIG:
            return recipient.email_address
    return None


def _resolve_forward_recipients(
    session: Session, mailbox: Mailbox, item: Item, addresses: list[Any]
) -> list[str]:
    """Canonicalize + de-dup a forward action's stored address list.

    Resolution is via ``user_by_address`` (primary OR alias, case-folded) —
    NEVER raw string equality — so an alias of the owner or of the original
    sender is caught exactly like the canonical address would be. Drops:

    * any address that resolves to the mailbox OWNER — a self-loop; and
    * any address that resolves (or, for an unresolvable/external sender,
      case-fold string-matches) to the ORIGINAL message's sender — reflecting
      the message straight back.

    An external (non-local) address has no ``User`` row, so it de-dups and
    compares on its case-folded string form instead.
    """
    owner_key = f"user:{mailbox.owner_user_id}"
    sender_address = _original_sender_address(item)
    sender_user = user_by_address(session, sender_address) if sender_address else None
    sender_key = (
        f"user:{sender_user.id}"
        if sender_user is not None
        else (sender_address.strip().lower() if sender_address else None)
    )

    resolved: dict[str, str] = {}
    for raw_address in addresses:
        address = str(raw_address).strip()
        if not address:
            continue
        user = user_by_address(session, address)
        key = f"user:{user.id}" if user is not None else address.lower()
        if key in (owner_key, sender_key):
            continue  # self-loop / reflect-back guard
        resolved.setdefault(key, user.primary_address if user is not None else address)
    return list(resolved.values())


def _build_forward_as_attachment(
    mailbox: Mailbox, item: Item, raw_original: bytes, recipients: list[str]
) -> bytes:
    """A new message From the owner with the original attached whole
    (``message/rfc822``, [MS-OXWSRULES] ForwardAsAttachmentToRecipients).

    ``add_attachment`` is given a PARSED :class:`~email.message.Message`, not
    the raw bytes: the content manager dispatches on the object's Python type,
    and a raw-``bytes`` content forces the generic bytes handler, which
    base64-encodes the payload — a real [RFC 2046] §5.2.1 violation for
    ``message/rfc822`` (only 7bit/8bit/binary are legal there) that corrupts
    the nested message on re-parse (its own headers come back ``None``, its
    body a base64 blob). Passing the parsed ``Message`` routes to the
    content manager's message handler instead, which nests it as a genuine
    sub-message (``Content-Transfer-Encoding: 8bit``, headers/body intact).
    """
    # The original is parsed with its attachments' base64 left out of the tree (a tree holds the
    # message as text, and the message is then written out; it peaked at 5.2 x the message): the
    # tree is written, and the lines are given back to what was written. Where they cannot be given
    # back, the original is parsed whole, as it always was.
    try:
        return _forward_as_attachment(mailbox, item, raw_original, recipients, tokens=True)
    except RunsError:
        logger.warning("a forwarded message's attachments could not be put back; parsed whole")
        return _forward_as_attachment(mailbox, item, raw_original, recipients, tokens=False)


def _forward_as_attachment(
    mailbox: Mailbox, item: Item, raw_original: bytes, recipients: list[str], *, tokens: bool
) -> bytes:
    if tokens:
        original_message, runs = parse_skeleton(
            raw_original, DEFAULT_POLICY, factory=SkeletonMessage
        )
    else:
        original_message, runs = parse_bytes(raw_original, DEFAULT_POLICY), None
    message = EmailMessage(policy=DEFAULT_POLICY)
    message["From"] = mailbox.owner.primary_address
    message["To"] = ", ".join(recipients)
    fit_addresses(message)
    message["Subject"] = f"FW: {item.subject}"
    message["Auto-Submitted"] = "auto-forwarded"
    message.set_content("This message has been forwarded to you. See the attached message.\n")
    message.add_attachment(original_message)
    written = message.as_bytes()
    if runs is None:
        return written
    return runs.fill(written, message.policy.linesep.encode("ascii"))


def _build_forward_inline(
    mailbox: Mailbox,
    item: Item,
    raw_original: bytes,
    recipients: list[str],
    original: ParsedMessage | None = None,
) -> bytes:
    """A new message From the owner, inlining the original's body + attachments
    under a standard forwarded-message preamble ([MS-OXWSRULES] ForwardToRecipients).

    Emits the body in the ORIGINAL's own type — ``text/html`` when
    ``original.native_body_type == 2`` (:attr:`~pyexchangeserver.content.mime.
    ParsedMessage.native_body` resolves to ``body_html`` in that case,
    content/mime.py:63-66), ``text/plain`` otherwise — mirroring
    :func:`pyexchangeserver.compose.compose_from_store`'s identical
    ``subtype = "html" if ... native_body_type == 2 else "plain"`` branch
    (compose.py:85). ``EmailMessage.set_content`` defaults to ``text/plain``
    with no subtype override, so forwarding an HTML original through the
    single ``set_content(body)`` call this used to make would send the HTML
    SOURCE as plain text — a recipient's MUA renders the literal ``<...>``
    tags instead of the formatted message. The preamble text is HTML-escaped
    before being embedded in the HTML branch (it is untrusted originator
    data — From/Subject/To off the ORIGINAL message — being placed into HTML
    markup, not a value that stays literal text like the plain branch).

    **Composed without a tree that holds the files**: the attachments
    are written, base64, in pieces into the message itself
    (:class:`~pyexchangeserver.compose.AttachedFiles`), so a forward of megabytes peaks at the
    message and a piece above what holds the files (it peaked at 8.6 x the message with the encoded
    text in a tree). What holds them while it runs is the rows ``item`` carries: the delivery's own
    decoded attachments, not copied.

    ``original`` is the reading of ``raw_original`` that the delivery holds
    (:attr:`~pyexchangeserver.pendingsend.HeldFacts.original`: the preamble's sender, date, subject
    and recipients, and the body, which a parse of the whole message was made for, decoding every
    attachment, only to find them). ``None``, or a reading made of other bytes, reads
    ``raw_original`` here, as the relay does for a send nobody composed. With no bytes at all
    (``b""``: the delivery's caller lets go of them and carries their length,
    :attr:`~pyexchangeserver.pendingsend.HeldFacts.size`) the reading is all there is, and the
    caller has matched it to that length (:func:`compose_pending`); with neither it is an error,
    not a parse of nothing, which would be a forward with no sender, no subject and no text.
    """
    if original is not None and raw_original and original.size != len(raw_original):
        original = None  # made of other bytes than these: these are read instead
    if original is None:
        if not raw_original:
            raise ValueError("an inline forward needs the original message or the reading of it")
        original = parse_message(raw_original)
    preamble = ["---------- Forwarded message ----------"]
    if original.sender is not None:
        preamble.append(f"From: {original.sender.formatted()}")
    if original.date_sent is not None:
        preamble.append(f"Date: {format_datetime(original.date_sent)}")
    preamble.append(f"Subject: {original.subject}")
    if original.to:
        preamble.append(f"To: {', '.join(addr.formatted() for addr in original.to)}")

    message = EmailMessage(policy=DEFAULT_POLICY)
    message["From"] = mailbox.owner.primary_address
    message["To"] = ", ".join(recipients)
    fit_addresses(message)
    message["Subject"] = f"FW: {item.subject}"
    message["Auto-Submitted"] = "auto-forwarded"
    if original.native_body_type == 2:
        preamble_html = "<br>\n".join(html.escape(line) for line in preamble)
        body = f"<p>{preamble_html}</p>\n<hr>\n{original.native_body}"
        message.set_content(body, subtype="html")
    else:
        body = "\n".join(preamble) + "\n\n" + original.native_body
        message.set_content(body)
    files = AttachedFiles(message)
    files.append(list(item.attachments), 0)
    return files.as_bytes()


def _forward_item(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    addresses: list[Any],
    *,
    as_attachment: bool,
    sends: list[PendingSend],
    reading: ParsedMessage | None = None,
) -> None:
    """Fire one matched rule's forward/forwardAsAttachment action.

    Composes FROM the mailbox owner (SPF/DKIM-aligned, no SRS needed) and
    submits with ``local_delivery_hooks=False`` (a LOCAL target's own rule engine must never
    re-enter on this forward) and ``save_to_sent=False`` (a rule forward has no
    user Sent-copy). See the module docstring for the full loop-safety layering.

    Only the DECISION is made here, inside the delivery's transaction: the guard, the recipients.
    The message is composed and submitted after the delivery commits
    (:mod:`pyexchangeserver.pendingsend`): what is recorded now is a
    ``composing`` outbound row and, in ``sends``, the bytes this delivery holds
    (:func:`compose_pending` is what makes the message from them, with the builders above).
    ``reading`` is the delivery's reading of the stored bytes: an inline forward is recorded with
    what it reads of the original (:attr:`~pyexchangeserver.pendingsend.HeldFacts.original`), so
    that composing it does not parse the original again, and then it reads none of the original's
    bytes: they are not carried either (``raw`` is ``b""`` and ``size`` the length), so that the
    delivery's caller does not hold the message through the composing (about 1 x its size). A
    forward as an attachment, which nests the original, carries the bytes.
    """
    raw_original = item.mime_blob
    if not raw_original or _is_auto_generated(raw_original):
        return
    recipients = permitted_recipients(
        session,
        mailbox,
        item,
        _resolve_forward_recipients(session, mailbox, item, addresses),
        names_destinations=True,
    )
    if not recipients:
        return
    kept = None if as_attachment else _without_attachments(reading, raw_original)
    held = HeldFacts(
        owner_address=mailbox.owner.primary_address,
        raw=raw_original if kept is None else b"",
        subject=item.subject,
        attachments=() if as_attachment else _held_attachments(item),
        original=kept,
        size=None if kept is None else len(raw_original),
    )
    action = PendingAction.FORWARD_AS_ATTACHMENT if as_attachment else PendingAction.FORWARD
    sends.append(
        record_pending_send(
            session, mailbox, held, action=action, recipients=recipients, item_id=item.id
        )
    )


def _without_attachments(reading: ParsedMessage | None, raw: bytes) -> ParsedMessage | None:
    """``reading`` less its attachments (the fields and bodies are shared, not copied), when it is
    the reading of ``raw`` (it carries the length of the bytes it was made of), else None. What an
    inline forward reads of the original; the decoded attachments are the rows' to hold."""
    if reading is None or reading.size != len(raw):
        return None
    return replace(reading, attachments=[])


def _held_attachments(item: Item) -> tuple[HeldAttachment, ...]:
    """The attachment rows of ``item`` as an inline forward reads them: the attributes
    :class:`~pyexchangeserver.compose.AttachedFiles` uses, and the content bytes the rows hold
    (the delivery's own, put back on them by :func:`~pyexchangeserver.store.accessor.holding`:
    none is copied)."""
    return tuple(
        HeldAttachment(
            attach_number=att.attach_number,
            name=att.name,
            content_type=att.content_type,
            content_id=att.content_id,
            content_location=att.content_location,
            is_inline=att.is_inline,
            content=att.content,
        )
        for att in item.attachments
    )


# --- Byte-preserving header helpers (policy local; primitives shared) ------
#
# `_redirect_item` must add an `Auto-Submitted` header without disturbing any
# OTHER byte of the original message — its docstring's "verbatim" claim, and
# the DKIM signature that claim exists to protect, depend on it.
# `smtp/inbound.py` already solved exactly this problem for
# `_strip_own_authres`/`stamp_inbound` (RFC 8601 anti-spoof stripping +
# Authentication-Results/Received stamping): split at the header/body
# boundary, split the header block into folding-aware header groups (RFC
# 5322 §2.2), keep/drop whole groups by name, then byte-prefix a fresh
# header onto whatever's left — never `email.message_from_bytes` +
# `.as_bytes()`, which refolds headers and re-encodes the body under
# whichever policy performs the round trip.
#
# The four line/group/boundary PRIMITIVES that technique is built from live
# in :mod:`pyexchangeserver.content.headers` and are imported below, not
# duplicated here: `smtp/inbound.py` imports `..eas.notify` (the Ping
# notification bus) at module scope, so importing ANYTHING from it — even a
# pure, DNS-free byte-shuffling helper — would pull `eas/` into this
# module's import chain, and this module's docstring's "never imports eas/"
# is not a stray remark (`eas/dataclasses/email.py` documents having moved
# `CATEGORIES_KEY`/`PT_UNICODE` store-side FOR THIS EXACT REASON). Rather
# than fork the primitives to dodge that — four copies of security-relevant
# RFC 5322 parsing that would need to stay in lockstep is exactly the kind
# of duplication that rots unnoticed — they were promoted to
# `content/headers.py`, a leaf module with NO subsystem import of its own
# (stdlib only), so both `smtp/inbound.py` and this module can depend on it
# without either pulling the other's dependency tree along. What stays LOCAL
# below (`_strip_header_group`, `_stamp_auto_submitted`) is redirect-specific
# POLICY, not a shared primitive: "drop every group with this name outright"
# is a different rule from `_strip_own_authres`'s "drop only a group whose
# authserv-id matches ours", so it has no shared home to move to.


def _strip_header_group(content: bytes, name: bytes) -> bytes:
    """Remove every header group named ``name`` (case-insensitive) from
    ``content``'s header block; every other byte — every other header, the
    separator, the entire body, original CRLF/LF choices included — is
    untouched.

    Unlike :func:`pyexchangeserver.smtp.inbound._strip_own_authres` (which
    only drops an ``Authentication-Results`` header matching one specific
    authserv-id, preserving any other), this drops EVERY group with the
    given name outright: an ``Auto-Submitted`` header has no "legitimate
    upstream hop with a different value" case to preserve — any prior value
    is being replaced, so all of them go. Built on the shared, subsystem-free
    primitives in :mod:`pyexchangeserver.content.headers` (see the module
    comment above) — this function itself is the redirect-specific policy on
    top of them, not something ``smtp/inbound.py`` has an equivalent of.

    The new message is the one copy that is made: the header block is rebuilt, and the separator
    and the body are carried over by a view (the old way copied the body to split it off, joined
    it, and copied it again: three of them).
    """
    block_end, _sep_end = header_block_bounds(content)
    groups = group_header_lines(split_header_lines(content[:block_end]))
    target = name.lower()
    kept: list[bytes] = []
    for group in groups:
        if header_group_name(group).lower() == target:
            continue  # drop: superseded by the fresh header being stamped on
        kept.extend(group)
    return b"".join([*kept, memoryview(content)[block_end:]])


_AUTO_SUBMITTED = b"Auto-Submitted: auto-forwarded\r\n"


def _stamp_auto_submitted(content: bytes, *, also_drop: tuple[bytes, ...] = ()) -> bytes:
    """Byte-preserving equivalent of ``del message["Auto-Submitted"];
    message["Auto-Submitted"] = "auto-forwarded"`` — the transform
    :func:`_redirect_item` needs, without the parse/``as_bytes()`` round trip
    that would refold every other header and re-encode the body (see the
    byte-preserving-header-helpers block above).

    Any existing ``Auto-Submitted`` header group is dropped
    (:func:`_strip_header_group`) and the fresh header is PREPENDED as a raw
    byte prefix — mirroring :func:`pyexchangeserver.smtp.inbound.
    stamp_inbound`'s own prepend-after-strip shape. CRLF is used for the new
    header line unconditionally (mirroring ``stamp_inbound``'s own choice):
    it is a new line being introduced, not a preserved one, so there is no
    "original line ending" to match, and CRLF is always valid on the wire
    regardless of what the rest of the message uses.

    ``also_drop``: the names of header groups to drop from ``content`` first
    (:func:`_strip_header_group` of each, one after the other), which a redirect does of the
    Return-Path: the bytes are those of the steps one after the other, and the message is copied
    once, not once for each (the redirect of a message of megabytes held
    four of them).
    """
    if also_drop:
        found = _in_one_copy(content, {name.lower() for name in also_drop})
        if found is not None:
            return found
        for name in also_drop:
            content = _strip_header_group(content, name)
    block_end, _sep_end = header_block_bounds(content)
    kept = _kept_lines(content[:block_end], b"auto-submitted")
    return b"".join([_AUTO_SUBMITTED, *kept, memoryview(content)[block_end:]])


def _kept_lines(block: bytes, *dropped: bytes) -> list[bytes]:
    """The lines of the header block ``block`` less the groups named (lower case) in ``dropped``."""
    return [
        line
        for group in group_header_lines(split_header_lines(block))
        if header_group_name(group).lower() not in dropped
        for line in group
    ]


def _in_one_copy(content: bytes, first: set[bytes]) -> bytes | None:
    """:func:`_stamp_auto_submitted` of ``content`` less the groups named in ``first`` (lower case),
    made without the copy of ``content`` less them that the steps one after the other make; None
    when that is not shown to be the same bytes.

    The second step reads the header block of the message the first made, which is that message's
    bytes up to its first blank line. That message is the header block with the groups gone and then
    the rest of ``content`` from where its block ended, so its first blank line is where they meet,
    and is looked for in the few bytes there are around it. If it is not there (nothing is left of
    the block, or the line ends do not make a blank line, or there was none) the steps are made one
    after the other."""
    block_end, _sep_end = header_block_bounds(content)
    head = b"".join(_kept_lines(content[:block_end], *first))
    rest = memoryview(content)[block_end:]
    end, sep_end = header_block_bounds(head + bytes(rest[:8]))
    if not head or end != len(head) or sep_end == end:
        return None
    return b"".join([_AUTO_SUBMITTED, *_kept_lines(head, b"auto-submitted"), rest])


def _redirect_item(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    addresses: list[Any],
    config: Config | None,
    sends: list[PendingSend],
) -> None:
    """Fire one matched rule's RedirectToRecipients action.

    Unlike :func:`_forward_item`, the ORIGINAL message bytes are resent
    verbatim — From/headers/body untouched, so an original DKIM signature
    survives — with only an ``Auto-Submitted: auto-forwarded`` header added
    (:func:`_stamp_auto_submitted`, BYTE-preserving — see the helpers block
    above for why a parse+re-serialize round trip is not good enough: it
    silently breaks DKIM for ``simple``-canonicalized or 8-bit-content
    signatures, i.e. much of real-world mail, even though ASCII-only/
    ``relaxed`` mail happens to survive a round trip by coincidence). Since
    the From is not rewritten to the owner, the envelope MAIL FROM is
    rewritten via SRS (:func:`pyexchangeserver.smtp.srs.srs_forward`)
    instead, so a downstream bounce routes back to us (SPF-aligned) and
    decodes to the original sender. A stored originator address
    ``srs_forward`` cannot rewrite at all (no ``@`` — a malformed/legacy
    stored value) is a defensive, logged skip of just this action, same
    posture as the SRS-not-configured guard below: the raised
    ``SrsMalformed`` is caught here rather than left to propagate into
    :func:`maybe_apply_rules`'s caller, whose SAVEPOINT would otherwise roll
    back every action every rule already applied to this delivery over one
    unrewritable address. See the module docstring's "Redirect (SRS)"
    section.

    Requires ``config`` with both ``srs_secret`` and ``srs_domain`` set — the
    write path already gates admission of RedirectToRecipients on this, so a
    config-less or SRS-less delivery reaching a stored redirect action here is
    an unexpected, defensive case: it is skipped (logged), never sent with an
    unrewritten envelope sender.

    The send is also ARC-sealed when it is composed, after the delivery commits
    (:mod:`pyexchangeserver.pendingsend` hands ``config`` + ``arc_seal=True`` to
    :func:`~pyexchangeserver.smtp.submission.prepare_submission`, as ``submit`` did;
    :func:`pyexchangeserver.smtp.submission._arc_seal`, RFC 8617): resending
    the original bytes verbatim necessarily breaks the original sender's
    SPF/DKIM alignment at OUR hop, so an ARC seal lets a downstream receiver
    (e.g. Gmail) trust "SPF/DKIM/DMARC passed for this message when WE
    received it" instead — removing the redirect DMARC caveat at the protocol
    level. Fully gated/fail-safe on the config carrying DKIM + authserv_id
    (see ``_arc_seal``'s docstring); with none of that configured this is a
    byte-identical no-op, same as before ARC sealing existed. Forward/
    replyWithMessage do NOT seal — they re-author From=owner (already
    DMARC-aligned as us) and carry no inbound Authentication-Results header
    to seal from.
    """
    if config is None or config.srs_secret is None or config.srs_domain is None:
        logger.warning(
            "redirect action skipped for mailbox %s item %s — SRS not configured on this delivery",
            mailbox.id,
            item.id,
        )
        return
    raw_original = item.mime_blob
    if not raw_original or _is_auto_generated(raw_original):
        return
    recipients = permitted_recipients(
        session,
        mailbox,
        item,
        _resolve_forward_recipients(session, mailbox, item, addresses),
        names_destinations=True,
    )
    if not recipients:
        return
    original_sender = _original_sender_address(item) or ""
    try:
        srs_from = srs_forward(original_sender, config.srs_domain, config.srs_secret)
    except SrsMalformed:
        logger.warning(
            "redirect action skipped for mailbox %s item %s — "
            "stored originator %r cannot be SRS-rewritten",
            mailbox.id,
            item.id,
            original_sender,
        )
        return
    # What is made of the message (:func:`compose_pending`) is made after the delivery commits,
    # and what the SRS rewriting decided is recorded now: the envelope sender, final. The ARC seal
    # hashes the whole message, so it is made there too.
    held = HeldFacts(owner_address=mailbox.owner.primary_address, raw=raw_original)
    sends.append(
        record_pending_send(
            session,
            mailbox,
            held,
            action=PendingAction.REDIRECT,
            recipients=recipients,
            item_id=item.id,
            srs_from=srs_from,
        )
    )


def _build_reply_from_template(
    mailbox: Mailbox, template: Item, to_address: str, original_message_id: str | None
) -> bytes:
    """Compose the ServerReplyWithMessage auto-reply MIME from a stored
    reply-TEMPLATE :class:`~pyexchangeserver.store.Item`.

    Mirrors :func:`pyexchangeserver.oof.build_oof_reply`'s shape — From the
    owner, To the original sender, In-Reply-To/References threading, the
    ``Auto-Submitted``/``X-Auto-Response-Suppress`` loop stamps — but sources
    the subject/body from the TEMPLATE item rather than ``OofSettings``, and
    with NO "Automatic reply:" subject prefix (the template is fully authored
    by the user, unlike OOF's canned text). Deliberately does NOT call
    :func:`pyexchangeserver.compose.compose_from_store`: that composer emits
    the ITEM's own stored To/Cc recipients, which would leak the template's
    authoring-time recipients (if any — a template is typically recipient-less)
    onto the live reply instead of addressing the matched message's sender.
    Date/Message-ID are left for :func:`pyexchangeserver.smtp.submission.submit`
    to backfill (the same minimalism as :func:`_build_forward_inline`/
    :func:`_build_forward_as_attachment`, which also go through ``submit``).
    """
    message = EmailMessage(policy=DEFAULT_POLICY)
    message["From"] = mailbox.owner.primary_address
    message["To"] = to_address
    fit_addresses(message)
    message["Subject"] = template.subject or ""
    if original_message_id:
        message["In-Reply-To"] = original_message_id
        message["References"] = original_message_id
    message["Auto-Submitted"] = "auto-replied"
    message["X-Auto-Response-Suppress"] = "All"
    subtype = "html" if template.native_body_type == 2 else "plain"
    message.set_content(template.body or "", subtype=subtype, charset="utf-8")
    return message.as_bytes()


def _reply_with_template_item(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    template_id: str,
    sends: list[PendingSend],
    suppressed: bool | None = None,
) -> None:
    """Fire one matched rule's ServerReplyWithMessage action.

    Loop safety reuses the FULL six-guard [RFC 3834] chain
    (:func:`pyexchangeserver.oof._suppresses_auto_reply`) rather than
    forward's narrower :func:`_is_auto_generated`: this action manufactures an
    unsolicited new message TO the sender — a genuine autoresponder — so
    bulk/list/precedence mail must be suppressed exactly like an OOF reply,
    not just bounces and already-automatic mail. Also never replies to SELF
    (a sender resolving to the mailbox owner) — an autoresponder answering
    its own owner would be a same-mailbox loop forward's self-loop guard
    doesn't need to consider (forward targets are rule-authored; this target
    is whoever sent the message). The template is resolved WITHIN this
    mailbox only (:func:`pyexchangeserver.ews.items.item_for_item_id`, no
    ``access`` — a foreign-mailbox id never resolves); a missing template or
    one with neither subject nor body is a defensive, logged skip — a
    mis-referenced/emptied template must never send a blank reply, but the
    rule itself still round-trips faithfully (same posture as redirect's
    SRS-not-configured skip). ``local_delivery_hooks=False`` on the final
    submit is the load-bearing loop guard: a local sender's own rule/OOF
    engine never re-enters on the reply it just received.

    Only the decision is made here, inside the delivery's transaction; the reply is composed and
    submitted after it commits (:mod:`pyexchangeserver.pendingsend`).
    ``suppressed`` is the answer of the guard chain that the delivery's reading holds
    (:attr:`~pyexchangeserver.delivery.PreparedDelivery.suppresses_auto_reply`, the answer
    :func:`~pyexchangeserver.oof._suppresses_auto_reply` gives for this very message), so that the
    transaction does not read the whole message again for the scheduling method; ``None`` asks the
    guards now, as every other caller does.
    """
    raw_original = item.mime_blob
    if not raw_original or (
        _suppresses_auto_reply(raw_original) if suppressed is None else suppressed
    ):
        return
    sender = _original_sender_address(item)
    if sender is None:
        return
    sender_user = user_by_address(session, sender)
    if sender_user is not None and sender_user.id == mailbox.owner_user_id:
        return  # never reply to self
    if not permitted_recipients(session, mailbox, item, [sender], names_destinations=False):
        return  # spam, Junk, or the hourly cap (rules/safeguards.py)
    template = item_for_item_id(session, mailbox, template_id)
    if template is None or not (template.subject or template.body):
        logger.warning(
            "replyWithMessage action skipped for mailbox %s item %s — "
            "template %s unresolvable or empty",
            mailbox.id,
            item.id,
            template_id,
        )
        return
    # The Message-ID the reply threads under is the item's: delivery stored it from this very
    # message's reading, which is what a second parse of the message here gave (and cost).
    held = HeldFacts(
        owner_address=mailbox.owner.primary_address,
        raw=b"",
        original_message_id=item.internet_message_id,
        template=HeldTemplate(template.subject, template.body, template.native_body_type),
    )
    sends.append(
        record_pending_send(
            session,
            mailbox,
            held,
            action=PendingAction.REPLY,
            recipients=[sender],
            item_id=item.id,
            template_id=template.id,
        )
    )


def _execute_actions(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    actions: list[Any],
    config: Config | None,
    sends: list[PendingSend],
    suppressed: bool | None = None,
    reading: ParsedMessage | None = None,
) -> bool:
    """Apply one matched rule's stored actions; ``False`` = the item was deleted (moved to Deleted
    Items): no rule after this one runs on it.

    MarkAsRead applies FIRST — before any Move/Copy, regardless of stored
    order (the pinned reorder, module docstring) — then the remaining actions
    run in stored order, skipping ``markRead`` entries (already applied).
    ``stop`` entries are Get-round-trip markers only; the ``is_stop`` column
    drives the halt in :func:`maybe_apply_rules`. Delete moves the item to Deleted Items and ends
    the rules that follow (the return value).
    Forward/forwardAsAttachment/redirect/replyWithMessage run LAST, in a
    second pass over ``entries``, regardless of stored order — also when a
    Delete is among them ("forward it and delete it" forwards it).
    ``config`` is only consulted by the redirect branch (SRS source); it is
    unused by every other action. The actions that send are recorded, not composed: each appends the
    :class:`~pyexchangeserver.pendingsend.PendingSend` it made to ``sends``, in the order the
    actions ran.
    """
    entries = [action for action in actions if isinstance(action, dict)]
    deleted = False
    if any(entry.get("markRead") for entry in entries):
        update_item(session, item, is_read=True)
    for entry in entries:
        if "move" in entry:
            move_item(session, item, _rule_folder(session, mailbox, entry["move"]))
        elif "copy" in entry:
            copy_item(session, item, _rule_folder(session, mailbox, entry["copy"]))
        elif "categorize" in entry:
            set_categories(session, item, [str(name) for name in entry["categorize"]])
        elif entry.get("delete"):
            # Delete is the move to Deleted Items it is in Exchange ([MS-OXWSRULES] t:Delete;
            # PermanentDelete is the destructive action, which this server does not offer): the
            # message can be got back, and the sending actions below still run
            trash = folder_by_role(session, mailbox.id, SpecialFolder.DELETED)
            if trash is not None and item.folder_id != trash.id:
                move_item(session, item, trash)
            deleted = True
    for entry in entries:
        if "forward" in entry:
            _forward_item(
                session,
                mailbox,
                item,
                entry["forward"],
                as_attachment=False,
                sends=sends,
                reading=reading,
            )
        elif "forwardAsAttachment" in entry:
            _forward_item(
                session,
                mailbox,
                item,
                entry["forwardAsAttachment"],
                as_attachment=True,
                sends=sends,
            )
        elif "redirect" in entry:
            _redirect_item(session, mailbox, item, entry["redirect"], config, sends)
        elif "replyWithMessage" in entry:
            _reply_with_template_item(
                session, mailbox, item, str(entry["replyWithMessage"]), sends, suppressed
            )
    return not deleted


def _load_envelope(rule: InboxRule) -> dict[str, Any]:
    """The rule's ``conditions_json`` envelope; raises loudly on a bad shape.

    Server-written JSON — a malformed row is a bug, not client input, so it
    propagates to the rules savepoint (logged there) rather than degrading to
    a match-all predicate that would silently fire the rule on everything.
    """
    data = json.loads(rule.conditions_json or "{}")
    if not isinstance(data, dict):
        raise ValueError(f"rule {rule.rule_id}: conditions_json is not a JSON object")
    return data


def _load_actions(rule: InboxRule) -> list[Any]:
    data = json.loads(rule.actions_json or "[]")
    if not isinstance(data, list):
        raise ValueError(f"rule {rule.rule_id}: actions_json is not a JSON list")
    return data


def maybe_apply_rules(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    parsed: ParsedMessage,
    config: Config | None = None,
    *,
    suppressed: bool | None = None,
) -> list[PendingSend]:
    """Evaluate the mailbox's enabled rules against a just-delivered Inbox item.

    Rules run in deterministic ``(priority ASC, id ASC)`` order — duplicate
    priorities are permitted, PidTagRuleSequence semantics. A matching rule
    runs its actions; its StopProcessingRules flag (``is_stop``) halts
    evaluation of later rules, as does a Delete action (the item is gone).

    **Meeting gate (ordering-fence safety, first cut):** fires ONLY on
    non-meeting ``IPM.Note`` items. ``IPM.Schedule.Meeting.*`` classes are
    skipped so a rule move/delete can never strand the tentative-appointment
    placement or race the DelegatesOnly owner-copy delete in the delegate
    fan-out (``delivery.py``'s ordering fences). Recorded deferral, not a
    silent gap — meeting-class rule evaluation is not done.

    ``parsed`` is the delivery seam's reading of the stored message
    (:attr:`~pyexchangeserver.delivery.PreparedDelivery.parsed`: what ``parse_message`` makes of
    ``item.mime_blob``, which is not the winmail.dat-expanded variant an item's fields are made
    from). The first-cut matchers evaluate the stored ``item`` only (the ``ews.aqs`` field
    matchers); an inline forward takes what it reads of the original from it, so that composing
    the forward does not parse the original again; header-level
    predicates can land without a signature change.

    ``config`` — threaded from :func:`pyexchangeserver.delivery.deliver` — is
    the SRS source for a RedirectToRecipients action (see
    :func:`_redirect_item`); ``None`` (the default) means any matched redirect
    action is skipped rather than fired, since it cannot be SRS-rewritten
    (only a config-carrying delivery, i.e. inbound SMTP, can trigger a
    redirect — see :func:`pyexchangeserver.delivery.deliver`'s docstring).

    Returns the sends the matched rules' forward, redirect and reply actions RECORDED, in order
    (:class:`~pyexchangeserver.pendingsend.PendingSend`): the decision to send is made here, in
    the delivery's transaction, and the message is composed after that commits, outside the lock
    (:mod:`pyexchangeserver.pendingsend`). ``suppressed`` is the answer
    of the autoresponder guard chain that the delivery's reading holds, for the reply action
    (:func:`_reply_with_template_item`).
    """
    sends: list[PendingSend] = []
    if item.message_class != "IPM.Note":
        return sends
    rules = session.scalars(
        select(InboxRule)
        .where(InboxRule.mailbox_id == mailbox.id, InboxRule.is_enabled.is_(True))
        .order_by(InboxRule.priority, InboxRule.id)
    ).all()
    for rule in rules:
        if not compile_rule_predicate(_load_envelope(rule), rule_id=rule.rule_id)(item):
            continue
        alive = _execute_actions(
            session, mailbox, item, _load_actions(rule), config, sends, suppressed, parsed
        )
        if not alive or rule.is_stop:
            break
    return sends


# --- The message a recorded send is, composed after the delivery committed --------------------
#
# The builders above read exactly these attributes of what they are given, and no others
# (``mailbox.owner.primary_address``, ``item.subject``, ``item.attachments`` and what
# :class:`~pyexchangeserver.compose.AttachedFiles` reads of each, ``template.subject`` /
# ``.body`` / ``.native_body_type``). After the delivery's transaction there is no session to read
# them from, and none is wanted: they are the plain data the delivery held
# (:class:`~pyexchangeserver.pendingsend.HeldFacts`), given the same names, so the builders run
# unchanged. No ORM row is made for them either: rows that point at each other are freed only by
# the cycle collector, and these hold the attachments' bytes.


@dataclass(frozen=True, slots=True)
class _OwnerView:
    primary_address: str


@dataclass(frozen=True, slots=True)
class _MailboxView:
    owner: _OwnerView


@dataclass(frozen=True, slots=True)
class _ItemView:
    subject: str
    attachments: tuple[HeldAttachment, ...]


def compose_pending(spec: ComposeSpec, held: HeldFacts) -> bytes:
    """The message a recorded send is: what the matching action composed inside the transaction
    before the send was recorded and composed later, made of the same inputs by the same builders,
    now from the bytes the delivery held (or the stored message, for the relay) after it committed.

    A forward is built by :func:`_build_forward_inline` or :func:`_build_forward_as_attachment`,
    a redirect is the original's bytes with only its Return-Path dropped and an Auto-Submitted
    stamped on (:func:`_stamp_auto_submitted`: every other byte, so an original DKIM signature
    survives), a reply is built by :func:`_build_reply_from_template`. It is what
    :func:`~pyexchangeserver.smtp.submission.prepare_submission` then makes the wire message of
    (and, for a redirect, ARC-seals).
    """
    owner = cast("Mailbox", _MailboxView(_OwnerView(held.owner_address)))
    recipients = list(spec.recipients)
    match spec.action:
        case PendingAction.FORWARD | PendingAction.FORWARD_AS_ATTACHMENT:
            item = cast("Item", _ItemView(held.subject, held.attachments))
            if spec.action is PendingAction.FORWARD_AS_ATTACHMENT:
                return _build_forward_as_attachment(owner, item, held.raw, recipients)
            # A send that carries its reading carries the length of the original and none of its
            # bytes: the reading is used if it is of that length. One that is not
            # leaves the builder with the bytes, or, with none, with nothing: an error.
            original = held.original
            if original is not None and original.size != held.source_size:
                original = None
            return _build_forward_inline(owner, item, held.raw, recipients, original)
        case PendingAction.REDIRECT:
            # The stored copy carries the Return-Path OUR server wrote at final delivery (the
            # original envelope sender); the resent message leaves under an SRS envelope, so that
            # header is no longer true of it (and a relay never writes one).
            return _stamp_auto_submitted(held.raw, also_drop=(b"return-path",))
        case PendingAction.REPLY:
            assert held.template is not None, "a reply is recorded with its template"
            template = cast("Item", held.template)
            return _build_reply_from_template(
                owner, template, spec.recipients[0], held.original_message_id
            )
    raise ValueError(f"unknown pending action {spec.action!r}")  # pragma: no cover
