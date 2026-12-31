"""Mail: the compose endpoints.

``GET  /mail/compose``          the panel; ``?to=`` (repeatable, ``Name <a@b>`` or ``a@b``),
                                ``?reply=`` / ``?replyall=`` / ``?forward=`` (a message id) or
                                ``?draft=`` (reopen a draft). htmx: the panel for ``<body>``; a
                                plain request: the Inbox page with the panel on it; the browser's
                                Back: the Inbox page
``GET  /mail/compose/suggest``  ``?q=`` JSON ``[{"name", "address", "also"}]``: contacts and
                                directory, the likely ones first, and what else finds each
``POST /mail/compose/save``     autosave: create or update the draft; JSON
``POST /mail/compose/send``     save and send; JSON
``POST /mail/compose/schedule`` Send later: the same fields and ``when`` (the time in the user's
                                zone); saves, checks that the message can be sent, holds it until
                                then; JSON (``scheduled.py``)
``POST /mail/compose/attach``   multipart (``compose_id``, ``mid``, ``cn``, ``file_name``,
                                ``file_type``, then ``file`` last), streamed with a byte counter;
                                JSON
``POST /mail/compose/attach/remove``  ``mid``, ``number``, ``cn``; JSON
``POST /mail/compose/discard``  ``mid``, ``cn``: delete a draft made in this compose (Don't Save);
                                ``204``, or ``409`` when it changed elsewhere and so was kept, or
                                the answer of a save when the message has gone or waits for its time

Save and send take: ``compose_id`` (the page's, 16-64 hex), ``mid`` and ``cn`` (the draft and its
change number once it exists; ``cn`` is checked: ``409`` and the current ``cn`` when the draft
changed elsewhere, unless ``force=1``), ``from``, ``to`` / ``cc`` / ``bcc`` (repeated), ``subject``,
``body`` (the editor's HTML), ``in_reply_to``, ``references``, ``source`` (``102|103|104:<mid>``),
``source_id`` (that message's Message-ID, by which it is found when it was moved meanwhile),
``forward`` (the original's mid) and ``forward_keep`` (its attachment numbers to take along), and
``unchanged=1`` when nothing was changed in the panel since the draft had the ``cn`` it names: the
draft stays as it is stored, and is sent so (which matters for one that another program wrote).

Every request also says whose it is: ``page``, a random name that one open panel gives itself (two
windows can have one draft open, with one ``compose_id``), and ``step``, the number of the request,
counting up. With them the server knows a page's own writes from somebody else's (:class:`_Turn`):
a page whose last answer was lost comes with the change number from before its own write, and that
is no conflict; a request that a later one has overtaken changes nothing. Only an upload may be
overtaken, by the saves that say they went beside it (``upload``, the ``step`` of the upload that is
still under way). A page that was open before the server was updated sends none of these, and is
judged by ``cn`` alone.

JSON answers: ``200 {"ok", "mid", "cn", "attachments"}`` (``"note"`` when something the user should
read came with the save; a file that a forward's first save took along has its number in the
original, ``forwarded``), ``409 {"conflict", "cn"}`` (and ``"mid"``, when the request named no
draft), ``410 {"gone"}`` (the draft was deleted elsewhere: it is never made again from a request
that names it, the page offers "Save as New Draft"), ``422 {"error"}``, ``413 {"error"}`` (an upload
over the cap). What is refused after a save has stored the draft has ``mid``, ``cn`` and
``attachments`` beside its ``error``, and a forward that cannot take all of its files along the
numbers of those in ``left_out``.

A message that went, or had gone before, is ``200 {"ok", "sent": true}``, and one that waits for its
time ``200 {"ok", "scheduled": true, "when"}``. When it has other people, another subject or another
text than the page holds now, the answer has ``earlier`` (``{"mid", "cn", "held", "attachments"}``
of that message) and ``error``, which says so in words; Send and Send later are ``422`` then.
``newer=1`` is how a page says that it was changed since a Send whose answer was lost. A save with
``unhold=1`` brings the message ``mid`` that waits back to Drafts first, to be saved over. (A page
that was open before the server was updated is told that a draft that waits is gone.)

The recipients are bounded BEFORE they are parsed (``drafts.MAX_RECIPIENT_CHARS``) and parsed off
the event loop, and so is the decoding of the urlencoded form itself (``MAX_FORM_BYTES``,
``MAX_FORM_FIELDS``). An upload is read part by part with a small cap on the form fields, holds one
of the two upload slots until its file is stored, and a malformed one is a ``422``, never a ``500``.

A save and a send do their whole-message work BEFORE the write transaction that stores it:
a read-only read of the facts, a compute with no session, then a short write
that checks again what the compute step relied on (``drafts`` has the three steps; ``_save`` and
``_send`` below run them on ``DbWork``, one call after the other, each taking its turn of the
browser's in-flight limit). The answers are those of the single transaction they replace. So do an
upload and the removal of a file: the draft's new MIME is composed before the
write, which used to compose it, from every file, under the write lock (``_attach`` and
``_remove``).

A Send has a fourth step, after its write has returned. A local
recipient's rule that forwards or replies is only RECORDED by the commit's delivery; the sends it
recorded come out of the write in its outcome and are composed here, on ``DbWork.settle``, outside
any write transaction and before the request is answered, so a forward is queued when the Send is
answered, as it was before the rules left the transaction. Nothing the step does changes the
answer.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import tempfile
import weakref
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl

from aiohttp import BodyPartReader, MultipartReader, web
from aiohttp.http_exceptions import HttpProcessingError
from multidict import CIMultiDict, CIMultiDictProxy, MultiDict, MultiDictProxy

from ....pendingsend import slot_size_of
from ....scheduledsend import REFUSALS, ScheduleRefusedError, check_due, now_utc
from ....smtp.submission import LargeMessageSlot
from ...core.dates import long_date
from ...core.dbwork import DbWork
from ...core.render import is_history_restore
from ...core.sessions import SessionInfo, request_prefs, request_zone, session_of
from ...core.textinput import strip_xml_illegal
from . import drafts
from .actions_routes import parse_id, parse_mids
from .compose_views import compose_panel
from .drafts import DraftData, DraftOutcome
from .model import AttachmentInfo
from .scheduled import parse_when, schedule_draft, unhold

if TYPE_CHECKING:
    from .routes import MailRoutes

logger = logging.getLogger(__name__)

_SOURCE = re.compile(r"(102|103|104):[0-9]{1,18}\Z")
_TYPE = re.compile(r"[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*\Z")
#: The header of a file's part as a browser writes it. A quote in the name is written ``%22``, so
#: what stands between the quotes is the whole name.
_FILE_PART = re.compile(r'form-data; name="file"; filename="([^"]*)"\Z')
#: Uploads in flight across the server.
MAX_UPLOADS = 2
CHUNK = 64 * 1024
#: Parts of one upload (``compose_id``, ``page``, ``step``, ``mid``, ``cn``, the file's name and
#: type, ``file``): more is not our page. Every part is an insert into a dict and a read, so the
#: count is bounded as well as the bytes.
MAX_PARTS = 12
#: The longest value read from a form field of an upload (compose id, draft id, change number).
FIELD_MAX = 200
#: The longest file name read from its own field, in bytes: the 255 characters that are kept of it,
#: of up to four bytes each.
NAME_FIELD_MAX = 1024
#: The largest form a save or send may post: the editor's HTML (2 million characters, up to three
#: bytes each once percent-encoded) and the recipients with room to spare.
MAX_FORM_BYTES = 8 * 1024 * 1024
#: The most fields it may hold (a recipient per chip, and about a dozen others).
MAX_FORM_FIELDS = 1000
#: The open panels whose last write is remembered. The one that wrote longest ago is forgotten
#: first, and is then judged by its change number alone, as every page is after a restart.
MAX_PAGES = 1000


@dataclass(slots=True)
class _Upload:
    """What an attach request held: the form fields, then the file."""

    fields: dict[str, str] = field(default_factory=dict)
    name: str = ""
    content_type: str = ""
    content: bytes | None = None


async def _small_field(part: BodyPartReader, limit: int = FIELD_MAX) -> str:
    """The first ``limit`` bytes of a form field, as text; the rest is not kept (the reader skips
    it on the way to the next part)."""
    data = b""
    while len(data) < limit and (chunk := await part.read_chunk(limit - len(data))):
        data += chunk
    return data.decode("utf-8", "replace")


class _UploadReader(MultipartReader):
    """The reader aiohttp gives a request, with the limits it has there, but for one thing: a part
    with a file name is a file whatever its type says. A browser takes the type from a table of its
    own, and Chrome's and Edge's calls a saved web page (``.mhtml``) ``multipart/related``."""

    multipart_reader_cls = MultipartReader

    def __init__(self, given: MultipartReader) -> None:
        vars(self).update(vars(given))

    def _get_part_reader(self, headers: CIMultiDictProxy[str]) -> MultipartReader | BodyPartReader:
        named = "filename" in headers.get("Content-Disposition", "").lower()
        if named and _stated_type(headers.get("Content-Type", "")).startswith("multipart/"):
            plain = CIMultiDict(headers)
            plain["Content-Type"] = "application/octet-stream"
            headers = CIMultiDictProxy(plain)
        return super()._get_part_reader(headers)


def _stated_type(text: str) -> str:
    """The type a browser states for a file, without its parameters."""
    return text.split(";", 1)[0].strip().lower()


@dataclass(frozen=True, slots=True)
class _Step:
    """Which request this is: the ``number`` it has among those of the open panel ``page`` (0: the
    page is from before the server was updated, and does not say), and the number of the ``upload``
    that this save goes beside (0: none)."""

    page: str
    number: int
    upload: int = 0

    @classmethod
    def of(cls, fields: Mapping[str, Any]) -> _Step:
        page, number = str(fields.get("page", "")), parse_id(fields.get("step"))
        if not number or not drafts.COMPOSE_ID.match(page):
            return cls("", 0)
        return cls(page, number, parse_id(fields.get("upload")) or 0)


@dataclass(frozen=True, slots=True)
class _Written:
    """What a page did last: the number of the request, the draft, and the change number the draft
    had after it (``None``: the draft is gone, sent or thrown away); the number of its last upload
    that was ``stored``, and of the ``upload`` it still waits for, if that was a save beside one;
    and the change number the page ``knew`` before a save in which it had changed nothing."""

    number: int
    mid: int | None
    change_number: int | None
    stored: int = 0
    upload: int = 0
    knew: int | None = None


class _Turn:
    """One request of a page, while no other request of that page runs
    (:meth:`ComposeRoutes._turn`)."""

    def __init__(
        self,
        step: _Step,
        key: tuple[int, str] | None = None,
        pages: OrderedDict[tuple[int, str], _Written] | None = None,
    ) -> None:
        self._step, self._key, self._pages = step, key, pages
        self.last = pages.get(key) if pages is not None and key is not None else None

    @property
    def late(self) -> bool:
        """The draft has this request already (a browser repeats one when a connection breaks), or a
        later one of the same page. It changes nothing: the user has gone on since. (Not an upload
        that was overtaken by what was typed beside it alone.)"""
        last, number = self.last, self._step.number
        return last is not None and number <= last.number and number != last.upload

    @property
    def repeated(self) -> bool:
        last, number = self.last, self._step.number
        return last is not None and number in (last.number, last.stored)

    def change_number(self, mid: int | None, posted: int | None) -> int | None:
        """The change number the draft must still have. The page's own last write counts as known to
        it, also when the answer that said so was lost, or when the page does not even know that
        the draft was made."""
        last = self.last
        if last is None or last.change_number is None or mid not in (None, last.mid):
            return posted
        return max(posted or 0, last.change_number)

    def knows(self, posted: int | None, known: int | None) -> bool:
        """Whether the page has seen what is in the draft with the change number ``known``. One that
        posts an older number has not, unless its own last save wrote nothing but the sender
        (``drafts._write_sender``) and the answer that said so was lost."""
        own = self.last is not None and self.last.knew == posted
        return posted is not None and (posted == known or own)

    def wrote(
        self,
        mid: int | None,
        change_number: int | None,
        *,
        file: bool = False,
        knew: int | None = None,
    ) -> None:
        """The draft has this request now (``file``: an upload)."""
        if self._pages is None or self._key is None:
            return
        step, last = self._step, self.last or _Written(0, None, None)
        stored = step.number if file else last.stored
        self._pages[self._key] = _Written(
            max(step.number, last.number),
            mid,
            change_number,
            stored=stored,
            upload=step.upload if step.upload > stored else 0,
            knew=knew,
        )
        self._pages.move_to_end(self._key)
        while len(self._pages) > MAX_PAGES:
            self._pages.popitem(last=False)


def _json(payload: object, status: int = 200) -> web.Response:
    return web.json_response(payload, status=status)


def _attachments(files: Iterable[AttachmentInfo]) -> list[dict[str, object]]:
    return [
        {"number": a.number, "name": a.name, "size": a.size, "type": a.content_type} for a in files
    ]


def _draft(outcome: DraftOutcome) -> dict[str, object]:
    """The draft as the page has to know it for its next request."""
    files = _attachments(outcome.attachments)
    for file, number in zip(files, outcome.forwarded, strict=False):
        file["forwarded"] = number
    return {"mid": outcome.mid, "cn": outcome.change_number, "attachments": files}


def _refusal(error: str, saved: DraftOutcome | None) -> web.Response:
    """The answer to what was refused: what the draft is now when it was ``saved`` before, and the
    files (their numbers in the original) for want of which a forward was not."""
    known = _draft(saved) if saved is not None and saved.status == "ok" else {}
    if saved is not None and saved.left_out:
        known["left_out"] = list(saved.left_out)
    return _json({"error": error or "That did not work.", **known}, 422)


def _answer(outcome: DraftOutcome, *, unnamed: bool = False, when: str = "") -> web.Response:
    """``unnamed``: the request named no draft, so a conflict has to say which one there is (the
    answer to the page's first save was lost). ``when``: the time a ``held`` message waits for."""
    if outcome.status == "ok":
        return _json(
            {
                "ok": True,
                **_draft(outcome),
                **({"note": outcome.note} if outcome.note else {}),
            }
        )
    if outcome.status in ("sent", "held"):
        now = {"sent": True} if outcome.status == "sent" else {"scheduled": True, "when": when}
        return _json({"ok": True, **now, **_earlier(outcome, when)})
    if outcome.status == "conflict":
        which = {"mid": outcome.mid} if unnamed else {}
        return _json({"conflict": True, "cn": outcome.change_number, **which}, 409)
    if outcome.status == "gone":
        return _json({"gone": True}, 410)
    return _refusal(outcome.error, outcome)


def _earlier(outcome: DraftOutcome, when: str) -> dict[str, object]:
    """What the answer says beside it when the message that has gone, or waits until ``when``, is an
    earlier version of what the page holds: so in words, and which message that is, for its files to
    be taken along into a new draft."""
    became = outcome.became
    if became is None or not became.earlier:
        return {}
    held = outcome.status == "held"
    how = f"is scheduled for {when}" if held else "has gone"
    version = {"mid": became.mid, "cn": became.change_number, "held": held}
    return {
        "error": f"An earlier version of this message {how}.",
        "earlier": {**version, "attachments": _attachments(became.attachments)},
    }


def _with_files(draft: DraftOutcome) -> DraftOutcome:
    """The ``draft`` as the answer to a request about one of its files: when it was sent, or waits
    for its time, there is none to put a file in."""
    return draft if draft.became is None else DraftOutcome("gone")


def _parse_recipients(
    fields: list[list[str]],
) -> list[tuple[list[drafts.Person], list[str]]]:
    """To, Cc and Bcc as people, those with no address yet among them (and named beside them), each
    list read no further than one more than the most a message may have."""
    return [
        drafts.parse_people(values, limit=drafts.MAX_RECIPIENTS, unfinished=True)
        for values in fields
    ]


def _decode_form(raw: bytes) -> MultiDictProxy[Any]:
    """A urlencoded body as aiohttp's ``request.post()`` decodes it (UTF-8, blank values kept),
    with a bound on the number of fields."""
    pairs = parse_qsl(
        raw.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=MAX_FORM_FIELDS
    )
    return MultiDictProxy(MultiDict(pairs))


def _clean_body(markup: str) -> str:
    """The editor's HTML through the compose policy, without the characters XML cannot hold."""
    return drafts.clean_body(strip_xml_illegal(markup[: drafts.MAX_BODY_CHARS]))


class ComposeRoutes:
    def __init__(self, pages: MailRoutes) -> None:
        self.pages = pages
        self.dbwork: DbWork = pages.dbwork
        self.config = pages.context.config
        self._uploads = asyncio.Semaphore(MAX_UPLOADS)
        # Held weakly, like DbWork's semaphores: a compose nobody is sending takes its lock with it.
        self._send_locks: weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        #: What each open panel did last, by mailbox and page; in memory alone, and bounded.
        self._pages: OrderedDict[tuple[int, str], _Written] = OrderedDict()
        self._page_locks: weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

    @asynccontextmanager
    async def _turn(self, info: SessionInfo, step: _Step) -> AsyncIterator[_Turn]:
        """The turn of one request of a page. The page sends them one after the other, but what it
        saves during an upload, or when it is left, goes beside what runs, and one it has given up
        can still be under way: here they wait for each other, so that what a page wrote is known
        when its next request is judged."""
        assert info.mailbox_id is not None
        if not step.number:
            yield _Turn(step)
            return
        key = (info.mailbox_id, step.page)
        lock = self._page_locks.get(key)
        if lock is None:
            lock = self._page_locks[key] = asyncio.Lock()
        async with lock:
            yield _Turn(step, key, self._pages)

    async def _present(
        self, info: SessionInfo, compose_id: str, mid: int | None, turn: _Turn
    ) -> DraftOutcome:
        """The answer to a request that changes nothing (:attr:`_Turn.late`): the draft as it is."""
        known = turn.last.change_number if turn.last is not None else None
        return await self.dbwork.read(
            drafts.draft_state, info.mailbox_id, compose_id, mid, known, key=info.id_hash
        )

    # -- the panel ------------------------------------------------------------------------------

    async def get_compose(self, request: web.Request) -> web.Response:
        if is_history_restore(request):
            # Back, to a page the panel was opened on. It is still open over whatever is shown, or
            # was closed, and then the message is gone or in Drafts: a new one is not asked for.
            return await self.pages.get_mail(request)
        info = session_of(request)
        assert info.mailbox_id is not None
        query = request.query
        ids = {
            name: parse_id(query.get(name)) for name in ("reply", "replyall", "forward", "draft")
        }
        if any(query.get(name) and ids[name] is None for name in ids):
            raise web.HTTPNotFound
        seed = await self.dbwork.read(
            drafts.new_compose,
            info.mailbox_id,
            info.user_id,
            zone=request_zone(request),
            clock=request_prefs(request).clock,
            to=query.getall("to", []),
            reply=ids["reply"],
            replyall=ids["replyall"],
            forward=ids["forward"],
            draft=ids["draft"],
            size_cap=drafts.attachments_cap(self.config),
            key=info.id_hash,
        )
        if seed is None:
            raise web.HTTPNotFound
        return await self.pages.overlay_response(
            request, compose_panel(seed, info.csrf_token, request_zone(request)), None, stays=True
        )

    async def get_suggest(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        needle = request.query.get("q", "")[:100]
        found = await self.dbwork.read(drafts.suggest, info.mailbox_id, needle, key=info.id_hash)
        return _json([{"name": p.name, "address": p.address, "also": p.also} for p in found])

    # -- save and send ----------------------------------------------------------------------------

    async def _form(self, request: web.Request, key: object) -> MultiDictProxy[Any] | web.Response:
        """The posted form. The page posts urlencoded text; aiohttp decodes that ON THE EVENT LOOP
        (a few MB of percent escapes cost most of a second there, stalling every protocol of the
        process), so it is read here and decoded on the web executor, under a size and a field
        bound. Anything else (a plain multipart form) goes to aiohttp as before."""
        if request.content_type != "application/x-www-form-urlencoded":
            return await request.post()
        if request.content_length is not None and request.content_length > MAX_FORM_BYTES:
            return _json({"error": "That message is too big to save."}, 413)
        try:
            return await self.dbwork.compute(_decode_form, await request.read(), key=key)
        except ValueError:
            return _json({"error": "That form is not valid."}, 422)

    async def _data(
        self, request: web.Request
    ) -> tuple[DraftData, int | None, int | None, bool, list[str], _Step] | web.Response:
        info = session_of(request)
        form = await self._form(request, info.id_hash)
        if isinstance(form, web.Response):
            return form
        compose_id = str(form.get("compose_id", ""))
        if not drafts.COMPOSE_ID.match(compose_id):
            return _json({"error": "This page is out of date: reload it."}, 422)
        # What is posted as recipients is bounded before any of it is parsed, and parsed off the
        # event loop: `getaddresses` over megabytes stalled every protocol at once.
        fields = [[str(v) for v in form.getall(name, [])] for name in ("to", "cc", "bcc")]
        if (
            sum(len(values) for values in fields) > drafts.MAX_RECIPIENT_VALUES
            or sum(len(v) for values in fields for v in values) > drafts.MAX_RECIPIENT_CHARS
        ):
            return _json({"error": f"At most {drafts.MAX_RECIPIENTS} recipients."}, 422)
        (to, bad_to), (cc, bad_cc), (bcc, bad_bcc) = await self.dbwork.compute(
            _parse_recipients, fields, key=info.id_hash
        )
        if len(to) + len(cc) + len(bcc) > drafts.MAX_RECIPIENTS:
            return _json({"error": f"At most {drafts.MAX_RECIPIENTS} recipients."}, 422)
        body = await self.dbwork.compute(_clean_body, str(form.get("body", "")), key=info.id_hash)
        source, source_id = str(form.get("source", "")), form.get("source_id")
        step = _Step.of(form)
        data = DraftData(
            compose_id=compose_id,
            sender=str(form.get("from", "")),
            to=tuple(to),
            cc=tuple(cc),
            bcc=tuple(bcc),
            subject=drafts.header_safe(strip_xml_illegal(str(form.get("subject", ""))))[
                : drafts.SUBJECT_MAX
            ],
            body=body,
            in_reply_to=strip_xml_illegal(str(form.get("in_reply_to", "")))[:998],
            references=strip_xml_illegal(str(form.get("references", "")))[:4000],
            source=source if _SOURCE.match(source) else "",
            source_id=None if source_id is None else strip_xml_illegal(str(source_id))[:998],
            forward_from=parse_id(form.get("forward")),
            forward_keep=parse_mids(form.get("forward_keep")),
            unchanged=form.get("unchanged") == "1",
            newer=form.get("newer") == "1",
            knows_held=step.number > 0,
            unhold=form.get("unhold") == "1",
            when=str(form.get("when", ""))[:40],
        )
        return (
            data,
            parse_id(form.get("mid")),
            parse_id(form.get("cn")),
            form.get("force") == "1",
            [*bad_to, *bad_cc, *bad_bcc],
            step,
        )

    async def post_save(self, request: web.Request) -> web.Response:
        parsed = await self._data(request)
        if isinstance(parsed, web.Response):
            return parsed
        data, mid, cn, force, _bad, step = parsed
        info = session_of(request)
        async with self._turn(info, step) as turn:
            if turn.late:
                outcome = await self._present(info, data.compose_id, mid, turn)
            else:
                if data.unhold and mid is not None:
                    cn = await self.dbwork.write(unhold, info.mailbox_id, mid, cn, key=info.id_hash)
                outcome = await self._save_in_turn(info, data, turn, mid=mid, cn=cn, force=force)
        return _answer(outcome, unnamed=mid is None, when=self._due(request, outcome))

    async def post_send(self, request: web.Request) -> web.Response:
        parsed = await self._data(request)
        if isinstance(parsed, web.Response):
            return parsed
        data, mid, cn, force, bad, step = parsed
        if bad:
            return _json({"error": f"“{bad[0]}” is not an e-mail address."}, 422)
        info = session_of(request)
        async with self._turn(info, step) as turn:
            outcome = await self._send(info, data, turn, mid=mid, cn=cn, force=force)
        left = outcome.saved
        if left is not None and left.became is not None:  # (it was no draft any more)
            when = self._due(request, left)
            earlier = _earlier(left, when)
            return _json(earlier, 422) if earlier else _answer(left, when=when)
        if outcome.status in ("sent", "already"):
            return _json({"ok": True, "sent": True})
        if outcome.status == "invalid":
            return _refusal(outcome.error, outcome.saved)
        which = left.mid if left is not None else None
        now = DraftOutcome(outcome.status, which, outcome.change_number, outcome.error)
        return _answer(now, unnamed=mid is None)

    async def post_schedule(self, request: web.Request) -> web.Response:
        """Send later: save what the page holds, check that it can be sent, and hold it until the
        time chosen (``when``, in the user's zone). Nothing is sent now."""
        parsed = await self._data(request)
        if isinstance(parsed, web.Response):
            return parsed
        data, mid, cn, force, bad, step = parsed
        if bad:
            return _json({"error": f"“{bad[0]}” is not an e-mail address."}, 422)
        zone = request_zone(request)
        due = parse_when(data.when, zone)
        if due is None:
            return _json({"error": "Choose a date and a time."}, 422)
        try:
            check_due(due, now_utc())
        except ScheduleRefusedError as refused:
            return _json({"error": REFUSALS[refused.code]}, 422)
        if not data.recipients:
            return _json({"error": "Add at least one recipient."}, 422)
        data = replace(data, knows_held=True)  # (whoever asks for it knows what it is)
        info = session_of(request)
        assert info.mailbox_id is not None
        key = info.id_hash
        lock = self._send_locks.get((info.mailbox_id, data.compose_id))
        if lock is None:
            lock = self._send_locks[(info.mailbox_id, data.compose_id)] = asyncio.Lock()
        # (one at a time per compose, as a Send is)
        async with self._turn(info, step) as turn, lock:
            left = await self.dbwork.read(
                drafts.answered_before, info.mailbox_id, info.user_id, data, mid, key=key
            )
            if left is not None:
                return await self._schedule_again(request, info, left, due)
            if turn.late:
                draft = await self._present(info, data.compose_id, mid, turn)
                return _refusal("This message was not scheduled. Try again.", draft)
            saved = await self._save_in_turn(
                info, data, turn, mid=mid, cn=cn, force=force, sending=True
            )
            if saved.became is not None:
                return await self._schedule_again(request, info, saved, due)
            if saved.status != "ok":
                return _answer(saved, unnamed=mid is None)
            assert saved.mid is not None
            slot = LargeMessageSlot()
            # (the message is prepared as a Send prepares it, and dropped: to know it can go)
            try:
                checked = await self._prepare(info, data, saved.mid, slot)
            finally:
                slot.release()
            if isinstance(checked, drafts.SendOutcome):
                if checked.status == "invalid":
                    return _refusal(checked.error, saved)
                return _answer(
                    DraftOutcome(checked.status, None, checked.change_number, checked.error)
                )
            del checked
            held = await self.dbwork.write(
                schedule_draft,
                info.mailbox_id,
                saved.mid,
                due,
                compose_id=data.compose_id,
                config=self.config,
                key=key,
            )
            if held.status == "ok":
                turn.wrote(None, None)
        if held.status == "invalid":
            return _refusal(held.error, saved)
        if held.status != "ok":
            return _answer(DraftOutcome(held.status, None, None, held.error))
        return self._scheduled(request, due)

    async def _schedule_again(
        self, request: web.Request, info: SessionInfo, left: DraftOutcome, due: datetime
    ) -> web.Response:
        """The answer to Send later for a message that is no draft any more (a second press, a retry
        after an answer that was lost, another tab). It is held once, as a Send sends once: one that
        waits already, and says what the page holds, waits until ``due`` from now on."""
        assert left.became is not None
        earlier = _earlier(left, self._due(request, left))
        if earlier:
            return _json(earlier, 422)
        if left.status == "sent":
            return _json({"error": "This message was sent already.", "sent": True}, 422)
        if left.became.due != due:
            held = await self.dbwork.write(
                schedule_draft,
                info.mailbox_id,
                left.became.mid,
                due,
                config=self.config,
                key=info.id_hash,
            )
            if held.status != "ok":  # (its time came, or somebody cancelled it, a moment ago)
                return _refusal(held.error or "This message was not scheduled. Try again.", None)
        return self._scheduled(request, due)

    def _due(self, request: web.Request, outcome: DraftOutcome) -> str:
        """The time a message waits for, as its user reads a time ("" for any other)."""
        due = outcome.became.due if outcome.became is not None else None
        return "" if due is None else self._read_as(request, due)

    @staticmethod
    def _read_as(request: web.Request, due: datetime) -> str:
        return long_date(due, request_zone(request), clock=request_prefs(request).clock)

    def _scheduled(self, request: web.Request, due: datetime) -> web.Response:
        return _json({"ok": True, "scheduled": True, "when": self._read_as(request, due)})

    async def _save_in_turn(
        self,
        info: SessionInfo,
        data: DraftData,
        turn: _Turn,
        *,
        mid: int | None,
        cn: int | None,
        force: bool,
        sending: bool = False,
    ) -> DraftOutcome:
        """:meth:`_save` for a request that has its ``turn``: the page's own last write is no
        conflict, and what is stored now is its last write."""
        known = turn.change_number(mid, cn)
        if force or not turn.knows(cn, known):  # (not the draft in which it changed nothing)
            data = replace(data, unchanged=False)
        saved = await self._save(info, data, mid=mid, cn=known, force=force, sending=sending)
        if saved.status == "ok":
            knew = cn if data.unchanged else None
            turn.wrote(saved.mid, saved.change_number, knew=knew)
        return saved

    async def _save(
        self,
        info: SessionInfo,
        data: DraftData,
        *,
        mid: int | None,
        cn: int | None,
        force: bool,
        sending: bool = False,
    ) -> DraftOutcome:
        """A save in its three phases (``drafts.save_draft`` runs the same ones in line), each a
        call of its own on ``DbWork`` and so each taking its turn of the browser's in-flight limit:
        what the rows answer by themselves is answered by the read-only read; else the MIME is
        composed with no session and the write stores it. Only the write holds the write lock."""
        assert info.mailbox_id is not None
        key = info.id_hash
        facts = await self.dbwork.read(
            drafts.read_save,
            info.mailbox_id,
            info.user_id,
            data,
            mid=mid,
            change_number=cn,
            force=force,
            config=self.config,
            sending=sending,
            snapshot=False,
            key=key,
        )
        if facts.outcome is not None:
            return facts.outcome
        if facts.needs_plan:
            # A save that edits a large draft, or takes large files along, waits for its
            # large-message slot HERE, on the event loop: no DbWork thread, session, transaction or
            # per-browser place is held while it waits. The compose then
            # runs inside the slot, and the slot goes back when it is over, before the write.
            slot = LargeMessageSlot()
            try:
                await slot.take_on_the_loop(facts.size)
                plan, forward = await self.dbwork.settle(
                    drafts.plan_saved, facts, data, key=key, slot=slot
                )
            finally:
                slot.release()
        else:
            plan, forward = None, facts.forward
        del facts  # (the snapshot is as big as the draft: let it go before the write)
        return await self.dbwork.write(
            drafts.write_save,
            info.mailbox_id,
            info.user_id,
            data,
            mid=mid,
            change_number=cn,
            force=force,
            config=self.config,
            sending=sending,
            forward=forward,
            plan=plan,
            key=key,
        )

    async def _prepare(
        self, info: SessionInfo, data: DraftData, mid: int, slot: LargeMessageSlot
    ) -> drafts.PreparedWebSend | drafts.SendOutcome:
        """The read, the load and the compute of a Send, for the draft the save made: the message
        prepared, or the answer when there is none to send. The read weighs the draft; the Send then
        takes the large-message slot into ``slot``, waiting for it if it must **here, on the event
        loop**, with no DbWork thread, session or transaction held, and
        the load only then reads the draft; the snapshot goes when this returns."""
        assert info.mailbox_id is not None
        key = info.id_hash
        facts = await self.dbwork.read(
            drafts.read_send, info.mailbox_id, info.user_id, data, mid, snapshot=False, key=key
        )
        if facts.outcome is not None:
            return facts.outcome
        await slot.take_on_the_loop(facts.size)
        facts = await self.dbwork.settle(
            drafts.load_send, info.mailbox_id, facts, slot, self.config.header_limits, key=key
        )
        if facts.outcome is not None:
            return facts.outcome
        prepared = await self.dbwork.compute(
            drafts.prepare_web_send, facts, self.config.header_limits, key=key
        )
        if prepared.refusal is not None:
            return drafts.SendOutcome("invalid", prepared.refusal)
        return prepared

    async def _send(
        self,
        info: SessionInfo,
        data: DraftData,
        turn: _Turn,
        *,
        mid: int | None,
        cn: int | None,
        force: bool,
    ) -> drafts.SendOutcome:
        """Save what the page holds, then send the draft as it is now: ``drafts.send_draft``'s
        steps, in the same order and with the same answers, each of the heavy ones before the
        transaction that stores its result.

        One compose is sent by one request at a time. The whole of a Send used to be one write
        transaction, so a second press of the same Send (a retry after a lost answer, another tab)
        waited for the first and then found its Sent copy: "already". Now that the save and the
        commit are transactions of their own, with seconds of preparation between them for a large
        message, a second press that ran beside the first would find the draft changed by the
        first's save and answer a conflict, and would prepare the message a second time. So it
        waits its turn here, and is answered "already". (The commit looks for the draft again, which
        the first Send has deleted: that is what keeps a Send from ever being made twice.)"""
        assert info.mailbox_id is not None
        key = info.id_hash
        lock = self._send_locks.get((info.mailbox_id, data.compose_id))
        if lock is None:
            lock = self._send_locks[(info.mailbox_id, data.compose_id)] = asyncio.Lock()
        async with lock:
            return await self._send_alone(info, data, turn, mid=mid, cn=cn, force=force, key=key)

    async def _send_alone(
        self,
        info: SessionInfo,
        data: DraftData,
        turn: _Turn,
        *,
        mid: int | None,
        cn: int | None,
        force: bool,
        key: str,
    ) -> drafts.SendOutcome:
        """The steps of :meth:`_send`, in the order ``drafts.send_draft`` takes them. The
        large-message slot is held by a handle from the preparation to the end of the commit and of
        the step after it that composes the rule sends the commit recorded, which run on different
        executor threads, and given back whatever way the request ends."""
        assert info.mailbox_id is not None
        left = await self.dbwork.read(
            drafts.answered_before, info.mailbox_id, info.user_id, data, mid, key=key
        )
        stop = drafts.after_save(left) if left is not None else None
        if stop is not None:
            return stop
        if turn.late:
            draft = await self._present(info, data.compose_id, mid, turn)
            error = "This message was not sent. Press Send again."
            return drafts.SendOutcome("invalid", error, saved=draft)
        if not data.recipients:
            return drafts.SendOutcome("invalid", "Add at least one recipient.")
        saved = await self._save_in_turn(
            info, data, turn, mid=mid, cn=cn, force=force, sending=True
        )
        stop = drafts.after_save(saved)
        if stop is not None:
            return stop
        assert saved.mid is not None
        slot = LargeMessageSlot()
        try:
            prepared = await self._prepare(info, data, saved.mid, slot)
            if isinstance(prepared, drafts.SendOutcome):
                return replace(prepared, saved=prepared.saved or saved)
            outcome = await self.dbwork.write(
                drafts.commit_web_send,
                info.mailbox_id,
                info.user_id,
                data,
                prepared,
                config=self.config,
                slot=slot,
                key=key,
            )
            # Committed: the message prepared (the wire bytes and the reading of them) is read by
            # nobody any more, and is let go of before the rule sends it recorded are composed, in
            # the slot, beside which it would otherwise stand until this request ended.
            # The sends hold the bytes THEY need.
            del prepared
            if outcome.status in ("sent", "already"):
                turn.wrote(None, None)
            if outcome.recorded:
                await self._compose_recorded(outcome, slot, key=key)
                # The sends it recorded are composed: what they held (the message and its files)
                # goes with them, and the outcome that is returned (and that this frame holds when
                # the slot is given back) is the answer and no more.
                outcome = replace(outcome, recorded=())
            return replace(outcome, saved=outcome.saved or saved)
        finally:
            slot.release()

    async def _compose_recorded(
        self, outcome: drafts.SendOutcome, slot: LargeMessageSlot, *, key: str
    ) -> None:
        """The step after a Send's write: compose and queue the rule sends the commit recorded, on
        ``DbWork.settle`` and before the slot is given back. The Send has committed, so nothing
        here may change its answer: a step that fails is logged, and the rows it did not fill are
        the relay's (``pendingsend.compose_stored_send`` finds them after their grace).

        A Send that took no slot (its message is small) may have recorded a forward that needs one
        (an inline forward is a third longer than its source): the Send's handle takes it here,
        on the event loop, so that the step on the web's executor finds its thread inside the slot
        and waits for nothing."""
        if not outcome.recorded:
            return
        try:
            if not slot.taken:
                await slot.take_on_the_loop(slot_size_of(outcome.recorded))
            await self.dbwork.settle(
                drafts.compose_recorded_sends, outcome.recorded, slot, self.config, key=key
            )
        except Exception:
            logger.exception(
                "a web Send committed, but its recorded rule sends were not composed; "
                "the relay will find them"
            )

    # -- attachments ------------------------------------------------------------------------

    async def post_attach(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        cap = self.config.web_max_body_bytes
        if not request.content_type.startswith("multipart/"):
            return _json({"error": "Nothing to attach."}, 422)
        # One of the two upload slots is held until the file is stored: a finished upload does not
        # wait with its bytes in memory for the database while others stream in.
        async with self._uploads:
            try:
                upload = await self._read_upload(request, info.mailbox_id, cap, info.id_hash)
            except (ValueError, RuntimeError, TypeError, HttpProcessingError):
                # a part that is itself multipart, a missing boundary, a truncated body ...
                return _json({"error": "That upload could not be read."}, 422)
            if isinstance(upload, web.Response):
                return upload
            mid = parse_id(upload.fields.get("mid"))
            if mid is None or upload.content is None:
                return _json({"error": "Nothing to attach."}, 422)
            content_type = upload.content_type
            if not _TYPE.match(content_type):
                content_type = mimetypes.guess_type(upload.name)[0] or "application/octet-stream"
            async with self._turn(info, _Step.of(upload.fields)) as turn:
                if turn.late:
                    compose_id = upload.fields.get("compose_id", "")
                    draft = await self._present(info, compose_id, mid, turn)
                    if draft.status == "ok" and not turn.repeated:
                        return _refusal("That file came too late. Attach it again.", draft)
                    return _answer(_with_files(draft))
                outcome = await self._attach(
                    info,
                    mid,
                    name=upload.name,
                    content_type=content_type,
                    content=upload.content,
                    change_number=turn.change_number(mid, parse_id(upload.fields.get("cn"))),
                    cap=cap,
                )
                if outcome.status == "ok":
                    turn.wrote(outcome.mid, outcome.change_number, file=True)
        return _answer(outcome)

    async def _attach(
        self,
        info: SessionInfo,
        mid: int,
        *,
        name: str,
        content_type: str,
        content: bytes,
        change_number: int | None,
        cap: int,
    ) -> DraftOutcome:
        """An upload in its three steps, each a call of its own on ``DbWork`` and so each taking its
        turn of the browser's in-flight limit: what the rows alone answer is answered by the
        read-only read; else the draft's new MIME is composed with no session (taking a
        large-message slot first, and waiting for it **on the event loop**, with no DbWork thread
        or transaction held) and the write stores the file and that MIME.
        Only the write holds the write lock. The caller holds one of the upload slots through all
        three: the file is in memory until it is stored."""
        assert info.mailbox_id is not None
        key = info.id_hash
        facts = await self.dbwork.read(
            drafts.read_upload,
            info.mailbox_id,
            mid,
            size=len(content),
            change_number=change_number,
            cap=cap,
            snapshot=False,
            key=key,
        )
        if facts.outcome is not None:
            return facts.outcome
        slot = LargeMessageSlot()
        try:
            await slot.take_on_the_loop(facts.size)
            plan = await self.dbwork.settle(
                drafts.plan_uploaded, facts, name, content_type, content, key=key, slot=slot
            )
        finally:
            slot.release()
        del facts  # (the snapshot is as big as the draft: let it go before the write)
        return await self.dbwork.write(
            drafts.add_file,
            info.mailbox_id,
            mid,
            name=name,
            content_type=content_type,
            content=content,
            change_number=change_number,
            cap=cap,
            plan=plan,
            key=key,
        )

    async def _read_upload(
        self, request: web.Request, mailbox_id: int, cap: int, key: object
    ) -> _Upload | web.Response:
        """The multipart body, part by part: the small form fields (compose id, draft, change
        number, the file's name and type) before the file, then the file, streamed to a spool with
        a byte counter. Anything that is not the file is read at most :data:`FIELD_MAX` bytes of
        (its name :data:`NAME_FIELD_MAX`; ``part.text()`` read a field whole, up to the 64 MiB
        body, before the old code cut it to 200 characters).

        The name comes in a field of its own because the header of the file's part does not carry
        it faithfully: a browser writes a quote in it as ``%22``, and aiohttp gives the header up
        for a name with two semicolons. A page from before that sends no such field, and the
        header is read; so it is for the type when the browser knows none and the field is empty."""
        upload = _Upload()
        reader = _UploadReader(await request.multipart())
        parts = 0
        while (part := await reader.next()) is not None:
            parts += 1
            if parts > MAX_PARTS:
                return _json({"error": "That is not an upload."}, 422)
            if not isinstance(part, BodyPartReader):
                continue
            unread = None
            if part.name is None:
                unread = _FILE_PART.match(part.headers.get("Content-Disposition", ""))
            if part.name != "file" and unread is None:
                limit = NAME_FIELD_MAX if part.name == "file_name" else FIELD_MAX
                upload.fields[part.name or ""] = await _small_field(part, limit)
                continue
            in_header = unread.group(1) if unread is not None else part.filename
            upload.name = upload.fields.get("file_name") or in_header or "attachment"
            stated = upload.fields.get("file_type") or part.headers.get("Content-Type", "")
            upload.content_type = _stated_type(stated)
            if upload.content_type.startswith("multipart/"):
                upload.content_type = "application/octet-stream"
            mid = parse_id(upload.fields.get("mid"))
            room = (
                await self.dbwork.read(drafts.attachments_room, mailbox_id, mid, cap, key=key)
                if mid is not None
                else None
            )
            if room is None:
                return _json({"gone": True}, 410)
            total = 0
            with tempfile.SpooledTemporaryFile(max_size=1 << 20) as spool:
                while chunk := await part.read_chunk(CHUNK):
                    total += len(chunk)
                    if total > room:
                        return _json({"error": "That file is too big."}, 413)
                    spool.write(chunk)
                spool.seek(0)
                upload.content = spool.read()
        return upload

    async def post_remove_attachment(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        form = await request.post()
        mid, number = parse_id(form.get("mid")), parse_id(form.get("number"))
        if mid is None or number is None:
            raise web.HTTPNotFound
        async with self._turn(info, _Step.of(form)) as turn:
            if turn.late:
                compose_id = str(form.get("compose_id", ""))
                return _answer(_with_files(await self._present(info, compose_id, mid, turn)))
            known = turn.change_number(mid, parse_id(form.get("cn")))
            outcome = await self._remove(info, mid, number, known)
            if outcome.status == "ok":
                turn.wrote(outcome.mid, outcome.change_number)
        return _answer(outcome)

    async def _remove(
        self, info: SessionInfo, mid: int, number: int, change_number: int | None
    ) -> DraftOutcome:
        """The removal of a file in its three steps, as :meth:`_attach` runs an upload's."""
        assert info.mailbox_id is not None
        key = info.id_hash
        facts = await self.dbwork.read(
            drafts.read_removal,
            info.mailbox_id,
            mid,
            number,
            change_number,
            snapshot=False,
            key=key,
        )
        if facts.outcome is not None:
            return facts.outcome
        # (the slot of a large draft is waited for here, on the event loop)
        slot = LargeMessageSlot()
        try:
            await slot.take_on_the_loop(facts.size)
            plan = await self.dbwork.settle(drafts.plan_removed, facts, number, key=key, slot=slot)
        finally:
            slot.release()
        del facts  # (the snapshot is as big as the draft: let it go before the write)
        return await self.dbwork.write(
            drafts.remove_file,
            info.mailbox_id,
            mid,
            number,
            change_number,
            plan=plan,
            key=key,
        )

    async def post_discard(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        form = await request.post()
        mid = parse_id(form.get("mid"))
        if mid is None:
            raise web.HTTPNotFound
        key = info.id_hash
        async with self._turn(info, _Step.of(form)) as turn:
            known = turn.change_number(mid, parse_id(form.get("cn")))
            if await self.dbwork.write(drafts.discard_draft, info.mailbox_id, mid, known, key=key):
                turn.wrote(mid, None)
                return web.Response(status=204)
            compose_id = str(form.get("compose_id", ""))
            left = await self.dbwork.read(
                drafts.draft_state, info.mailbox_id, compose_id, mid, known, key=key
            )
        if left.status == "conflict" or left.became is not None:
            return _answer(left, when=self._due(request, left))
        return web.Response(status=204)

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get("/mail/compose", self.get_compose),
            web.get("/mail/compose/suggest", self.get_suggest),
            web.post("/mail/compose/save", self.post_save),
            web.post("/mail/compose/send", self.post_send),
            web.post("/mail/compose/schedule", self.post_schedule),
            web.post("/mail/compose/attach", self.post_attach),
            web.post("/mail/compose/attach/remove", self.post_remove_attachment),
            web.post("/mail/compose/discard", self.post_discard),
        ]
