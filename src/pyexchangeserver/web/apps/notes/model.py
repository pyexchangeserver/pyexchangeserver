"""Notes: the typed layer over the store, owned by the CRN lane.

A note is an ``IPM.StickyNote`` item in an ``IPF.StickyNote`` folder (the default Notes folder and
every folder the user made). WRITE TABLE: ``E`` is the EAS data class
(``eas/dataclasses/notes.py``), ``W`` the EWS write path (``ews/operations/createitem.py`` and
``updateitem.py``: the generic ``t:Item`` of macOS Notes). The parity tests
(``tests/web/crn/test_notes_parity.py``) compare each row with an EWS CreateItem / UpdateItem and
read the result back over EAS Sync (Type 1 plain, Type 2 HTML) and EWS GetItem.

=========================== ====================================== ============================
stored column               value                                  written by
=========================== ====================================== ============================
Item.subject                the FIRST LINE of the note's text      E Subject; W t:Subject
Item.body                   the note as HTML, ``<html><body>`` +   E Body; W t:Body
                            blocks + ``</body></html>``
Item.native_body_type       ``2`` (HTML) on every web save         E Body Type; W BodyType="HTML"
ews:msg:Modified            ``1`` once a save changed a note      W (UpdateItem marks a note
                            that had text (``IsUnmodified``        it edited, as it does a message)
                            false); the first text of a new
                            note is its creation
=========================== ====================================== ============================

Nothing else is written, so everything else a Mac or phone keeps on a note (its colour, size and
position extended properties, Categories) is left exactly as it is on every save.

The body. macOS Notes writes an HTML body (``BodyType="HTML"``) on every create and edit, the
iPhone writes plain text (``Type 1``). The web writes HTML on every save that changes the note:
what the Mac would do. A plain note from the iPhone therefore becomes an HTML note when the web
saves it (and is not touched when it is only opened). The phone still reads it right: EAS turns a
stored HTML body into text for a Type-1 request (``html_to_text``: one line per block) and serves
it verbatim for Type 2. The text the web stores is cleaned (``nh3`` allow-list: blocks, headings,
lists, bold/italic/underline/strike, code, links; no styles, scripts, images or classes beyond
``dashed`` on a list), because the Mac and the phone render it in a web view.

The Subject. The iPhone lists a note by its Subject, so the web sets it to the first line of the
note on every save (the Mac keeps the OLD title as Subject on an edit: this is the one
intended difference from an EWS UpdateItem). Opening a note never changes it.
"""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass
from datetime import datetime

import nh3
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .... import folderactions
from ....content.textconv import html_to_text
from ....eas.dataclasses.notes import BODY_HTML, BODY_PLAIN, PT_UNICODE
from ....store import (
    Folder,
    Item,
    ItemProperty,
    SpecialFolder,
    child_folder_named,
    create_folder,
    create_item,
    current_watermark,
    delete_folder,
    delete_item,
    move_item,
    update_folder,
    update_item,
)
from ....store.constants import MSG_MODIFIED
from ....store.service import folder_by_role
from ...core.htmlguard import check
from ...core.textinput import strip_xml_illegal

#: What ``ews/serializers.py`` keeps for "a client edited this item after it was created"
#: (``MSG_MODIFIED``; a test checks the two spellings agree).
MODIFIED_KEY = MSG_MODIFIED

NOTE_CLASS = "IPM.StickyNote"
FOLDER_CLASS = "IPF.StickyNote"

NAME_LIMIT = 100
SUBJECT_LIMIT = 255
#: The most characters of HTML one note may hold (the request body limit is far above this).
HTML_LIMIT = 500_000
SNIPPET_LIMIT = 100
LIST_LIMIT = 500

#: A new note: one empty title line.
BLANK_FRAGMENT = "<h1><br></h1>"

#: What a saved note may contain (the editor makes these; the Mac and the phone show them).
_TAGS = {
    "div",
    "p",
    "br",
    "h1",
    "h2",
    "h3",
    "pre",
    "blockquote",
    "ul",
    "ol",
    "li",
    "b",
    "strong",
    "i",
    "em",
    "u",
    "s",
    "strike",
    "del",
    "code",
    "span",
    "a",
}
_ATTRIBUTES = {"a": {"href"}, "ul": {"class"}}
_SCHEMES = {"http", "https", "mailto", "tel"}
_BLANK_RUN = re.compile(r"\s+")
#: The most characters of markup read for its text when the sanitizer is not given the markup.
_UNPARSED_LIMIT = 1_000_000


def clean_fragment(markup: str) -> str:
    """``markup`` (a whole document or a fragment) as the allow-listed blocks it holds. Markup too
    deeply nested to hand to the sanitizer (``core.htmlguard``) comes back as its text, a block
    per line."""
    if not check(markup).ok:
        return text_blocks(html_to_text(markup[:_UNPARSED_LIMIT], links=False).strip())
    cleaned = nh3.clean(
        markup,
        tags=_TAGS,
        attributes=_ATTRIBUTES,
        url_schemes=_SCHEMES,
        link_rel="noopener noreferrer",
        strip_comments=True,
    )
    return cleaned.replace("\r\n", "\n")


def document_of(fragment: str) -> str:
    """The stored body of a note: the blocks inside the ``<html><body>`` wrapper EWS and EAS use."""
    return f"<html><body>{fragment}</body></html>"


def text_blocks(text: str) -> str:
    """Plain text (an iPhone note) as editor blocks: one ``<div>`` per line."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "".join(f"<div>{html_lib.escape(line, quote=False) or '<br>'}</div>" for line in lines)


def note_text(body: str | None, native_body_type: int | None) -> str:
    """The text of a note as a reader sees it, lines separated by ``\\n``."""
    stored = body or ""
    if native_body_type == BODY_HTML:
        stored = html_to_text(stored)
    return stored.replace("\r\n", "\n").replace("\r", "\n").strip()


def editor_fragment(body: str | None, native_body_type: int | None) -> str:
    """What the editor opens: the cleaned HTML of an HTML note, the lines of a plain one."""
    stored = body or ""
    if native_body_type == BODY_HTML:
        return clean_fragment(stored)
    return text_blocks(stored.strip("\r\n")) if stored.strip() else ""


def title_of(text: str) -> str:
    """The first non-blank line of the note (its Subject and the list's title)."""
    for line in text.split("\n"):
        line = line.strip()
        if line:
            return line[:SUBJECT_LIMIT]
    return ""


def snippet_of(text: str) -> str:
    """What follows the title line, on one line."""
    seen_title = False
    rest: list[str] = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        if not seen_title:
            seen_title = True
            continue
        rest.append(line.strip())
    return _BLANK_RUN.sub(" ", " ".join(rest))[:SNIPPET_LIMIT]


# ---- read shapes --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NoteRow:
    """A note as the list shows it."""

    mid: int
    change_number: int
    fid: int
    folder: str
    title: str
    snippet: str
    modified: datetime


@dataclass(frozen=True, slots=True)
class Note:
    """A note as the editor opens it."""

    mid: int
    change_number: int
    fid: int
    folder: str
    title: str
    html: str
    #: The note is plain text (made on the iPhone) until the web saves a change to it.
    is_plain: bool
    modified: datetime


@dataclass(frozen=True, slots=True)
class NotesFolder:
    fid: int
    name: str
    is_default: bool
    count: int


@dataclass(frozen=True, slots=True)
class NotesPage:
    """Everything the Notes page reads, in one snapshot."""

    rows: tuple[NoteRow, ...]
    folders: tuple[NotesFolder, ...]
    total: int
    watermark: int


# ---- folders ------------------------------------------------------------------------------------


def note_folders(session: Session, mailbox_id: int) -> list[Folder]:
    """Every ``IPF.StickyNote`` folder: the default Notes folder first, then by name."""
    folders = list(
        session.scalars(
            select(Folder).where(
                Folder.mailbox_id == mailbox_id, Folder.folder_class == FOLDER_CLASS
            )
        )
    )
    return sorted(
        folders,
        key=lambda f: (
            f.special_role != SpecialFolder.NOTES.value,
            f.display_name.casefold(),
            f.fid,
        ),
    )


def note_folder_fids(session: Session, mailbox_id: int) -> list[int]:
    return [f.fid for f in note_folders(session, mailbox_id)]


def _folder(session: Session, mailbox_id: int, fid: int) -> Folder | None:
    """The notes folder with this ``fid`` (0: the default one); None for any other folder."""
    if fid == 0:
        return folder_by_role(session, mailbox_id, SpecialFolder.NOTES)
    return session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox_id, Folder.fid == fid, Folder.folder_class == FOLDER_CLASS
        )
    )


def _root_fid(session: Session, mailbox_id: int) -> int | None:
    root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
    return None if root is None else root.fid


def clean_folder_name(name: str) -> str:
    return " ".join(strip_xml_illegal(name).split())[:NAME_LIMIT]


def _name_taken(
    session: Session, mailbox_id: int, parent: int, name: str, *, keep: int | None = None
) -> bool:
    return child_folder_named(session, mailbox_id, parent, name, exclude_fid=keep) is not None


def subtree_counts(session: Session, mailbox_id: int, fid: int) -> tuple[int, int]:
    """``(folders, items)`` below the folder ``fid``: its subfolders at every depth, and what they
    hold. Deleting a folder deletes this much with it (``store.delete_folder`` takes the whole
    subtree), which a count of the folder's own items would not tell."""
    seen = {fid}
    row_ids: list[int] = []
    frontier = [fid]
    while frontier:
        children = session.execute(
            select(Folder.id, Folder.fid).where(
                Folder.mailbox_id == mailbox_id, Folder.parent_fid.in_(frontier)
            )
        ).all()
        frontier = [child.fid for child in children if child.fid not in seen]
        seen.update(frontier)
        row_ids += [child.id for child in children if child.fid in frontier]
    if not row_ids:
        return 0, 0
    items = session.scalar(select(func.count(Item.id)).where(Item.folder_id.in_(row_ids))) or 0
    return len(row_ids), items


def create_notes_folder(session: Session, mailbox_id: int, name: str) -> NotesFolder | None:
    """A new folder (``IPF.StickyNote`` under the mailbox's top folder, served to the phone and the
    Mac like any notes folder); None for a blank name or one a sibling folder already has."""
    name = clean_folder_name(name)
    root = _root_fid(session, mailbox_id)
    if not name or root is None or _name_taken(session, mailbox_id, root, name):
        return None
    folder = create_folder(
        session,
        mailbox_id=mailbox_id,
        parent_fid=root,
        display_name=name,
        folder_class=FOLDER_CLASS,
    )
    return NotesFolder(folder.fid, folder.display_name, False, 0)


def rename_notes_folder(session: Session, mailbox_id: int, fid: int, name: str) -> str:
    """``""`` when done, else ``missing`` | ``default`` (the default folder keeps its name) |
    ``name`` (blank or taken)."""
    folder = _folder(session, mailbox_id, fid)
    if folder is None or fid == 0:
        return "missing"
    if folder.special_role is not None:
        return "default"
    name = clean_folder_name(name)
    # a sibling is a folder with the same PARENT (a folder a Mac nested keeps its parent)
    parent = folder.parent_fid if folder.parent_fid is not None else _root_fid(session, mailbox_id)
    if not name or parent is None or _name_taken(session, mailbox_id, parent, name, keep=fid):
        return "name"
    if name != folder.display_name:
        update_folder(session, folder, display_name=name)
    return ""


def delete_notes_folder(session: Session, mailbox_id: int, fid: int) -> str:
    """Delete a folder and the notes in it. ``""`` when done, else ``missing`` | ``default`` |
    ``protected`` (a built-in folder sits inside it)."""
    folder = _folder(session, mailbox_id, fid)
    if folder is None or fid == 0:
        return "missing"
    refusal = folderactions.deletion_refusal(session, folder)
    if refusal is folderactions.Refusal.DISTINGUISHED:
        return "default"
    if refusal is folderactions.Refusal.DISTINGUISHED_BELOW:
        return "protected"
    delete_folder(session, folder)
    return ""


# ---- reading notes ------------------------------------------------------------------------------


def _like(token: str) -> str:
    escaped = token.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def notes_page(
    session: Session, mailbox_id: int, *, fid: int | None = None, query: str = ""
) -> NotesPage:
    """The notes of one folder (``fid``) or of all (None), newest edit first; ``query`` keeps those
    whose title or text holds EVERY word of it (a ``LIKE`` over the subject and the body narrows
    the read; the words are then checked against the text a reader sees, so markup never matches).
    The folders come with the count of ALL their notes."""
    folders = note_folders(session, mailbox_id)
    by_id = {f.id: f for f in folders}
    counts: dict[int, int] = {}
    if by_id:
        for folder_id, count in session.execute(
            select(Item.folder_id, func.count(Item.id))
            .where(Item.folder_id.in_(list(by_id)), Item.message_class.like(f"{NOTE_CLASS}%"))
            .group_by(Item.folder_id)
        ):
            counts[folder_id] = count
    wanted = [f.id for f in folders if fid is None or f.fid == fid]
    statement = (
        select(
            Item.mid,
            Item.change_number,
            Item.folder_id,
            Item.subject,
            Item.body,
            Item.native_body_type,
            Item.updated_at,
        )
        .where(Item.folder_id.in_(wanted), Item.message_class.like(f"{NOTE_CLASS}%"))
        .order_by(Item.updated_at.desc(), Item.mid.desc())
    )
    words = query.casefold().split()[:6]
    for word in words:
        like = _like(word)
        statement = statement.where(
            or_(
                func.lower(Item.subject).like(like, escape="\\"),
                func.lower(Item.body).like(like, escape="\\"),
            )
        )
    rows = []
    for head in session.execute(statement.limit(LIST_LIMIT)).all() if wanted else []:
        text = note_text(head.body, head.native_body_type)
        if words and not all(word in f"{head.subject}\n{text}".casefold() for word in words):
            continue
        folder = by_id[head.folder_id]
        rows.append(
            NoteRow(
                head.mid,
                head.change_number,
                folder.fid,
                folder.display_name,
                title_of(text) or head.subject.strip()[:SUBJECT_LIMIT],
                snippet_of(text),
                head.updated_at,
            )
        )
    shown = tuple(
        NotesFolder(
            f.fid,
            f.display_name,
            f.special_role == SpecialFolder.NOTES.value,
            counts.get(f.id, 0),
        )
        for f in folders
    )
    return NotesPage(
        tuple(rows), shown, sum(counts.values()), current_watermark(session, mailbox_id)
    )


def _note_item(session: Session, mailbox_id: int, mid: int) -> Item | None:
    """The note with this ``mid``, only when it is in one of this mailbox's notes folders."""
    return session.scalar(
        select(Item)
        .join(Folder, Folder.id == Item.folder_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.mid == mid,
            Item.message_class.like(f"{NOTE_CLASS}%"),
            Folder.folder_class == FOLDER_CLASS,
        )
    )


def _note_of(session: Session, item: Item) -> Note:
    folder = session.get(Folder, item.folder_id)
    assert folder is not None
    text = note_text(item.body, item.native_body_type)
    return Note(
        item.mid,
        item.change_number,
        folder.fid,
        folder.display_name,
        title_of(text) or item.subject.strip()[:SUBJECT_LIMIT],
        editor_fragment(item.body, item.native_body_type),
        item.native_body_type != BODY_HTML,
        item.updated_at,
    )


def get_note(session: Session, mailbox_id: int, mid: int) -> Note | None:
    item = _note_item(session, mailbox_id, mid)
    return None if item is None else _note_of(session, item)


def note_change_number(session: Session, mailbox_id: int, mid: int) -> int | None:
    """The note's current ``change_number`` (None: it is not there)."""
    item = _note_item(session, mailbox_id, mid)
    return None if item is None else item.change_number


# ---- writing ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Saved:
    """The outcome of a write: ``note`` when written, else ``problem``
    (``conflict`` | ``missing`` | ``no-folder`` | ``too-long``)."""

    note: Note | None = None
    problem: str = ""
    watermark: int = 0


def create_note(session: Session, mailbox_id: int, fid: int = 0) -> Saved:
    """A new empty note in folder ``fid`` (0: the default Notes folder): the shape macOS Notes
    creates, an HTML body with no text and an empty Subject."""
    folder = _folder(session, mailbox_id, fid)
    if folder is None:
        return Saved(problem="no-folder")
    item = create_item(
        session,
        folder=folder,
        message_class=NOTE_CLASS,
        subject="",
        native_body_type=BODY_HTML,
        body=document_of(BLANK_FRAGMENT),
    )
    return Saved(_note_of(session, item), watermark=current_watermark(session, mailbox_id))


def save_note(session: Session, mailbox_id: int, mid: int, change_number: int, html: str) -> Saved:
    """Save the editor's HTML, unless the note changed elsewhere since the editor was made. The
    body becomes cleaned HTML (native type 2) and the Subject its first line. A save that changes
    nothing (the same HTML already stored) writes nothing and keeps the change number."""
    item = _note_item(session, mailbox_id, mid)
    if item is None:
        return Saved(problem="missing")
    if item.change_number != change_number:
        return Saved(problem="conflict")
    if len(html) > HTML_LIMIT:
        return Saved(problem="too-long")
    # XML-1.0-illegal characters go before the allow-list (typed or pasted) and after it (a numeric
    # reference such as ``&#1;`` is a raw control character once nh3 has written it out): EWS puts
    # the body in XML for the Mac.
    document = document_of(strip_xml_illegal(clean_fragment(strip_xml_illegal(html))))
    subject = title_of(note_text(document, BODY_HTML))
    if item.native_body_type == BODY_HTML and item.body == document and item.subject == subject:
        return Saved(_note_of(session, item), watermark=current_watermark(session, mailbox_id))
    if not is_empty(item):  # the first text of a new note is its creation, not an edit
        _mark_modified(item)
    update_item(session, item, subject=subject, body=document, native_body_type=BODY_HTML)
    return Saved(_note_of(session, item), watermark=current_watermark(session, mailbox_id))


def _mark_modified(item: Item) -> None:
    """Set ``ews:msg:Modified`` to ``1`` as EWS UpdateItem does when it changes a note."""
    row = next((p for p in item.properties if p.prop_key == MODIFIED_KEY), None)
    if row is None:
        item.properties.append(
            ItemProperty(prop_key=MODIFIED_KEY, prop_type=PT_UNICODE, value_text="1")
        )
    else:
        row.value_text = "1"


def is_empty(item: Item) -> bool:
    return not note_text(item.body, item.native_body_type) and not item.subject.strip()


def discard_if_empty(session: Session, mailbox_id: int, mid: int) -> bool:
    """Delete a note nobody wrote anything in (a new note that was left). True when deleted."""
    item = _note_item(session, mailbox_id, mid)
    if item is None or not is_empty(item):
        return False
    delete_item(session, item)
    return True


def delete_note(session: Session, mailbox_id: int, mid: int) -> bool:
    """Delete the note for good (the Mac's DeleteItem is a hard delete); False when it is
    not there."""
    item = _note_item(session, mailbox_id, mid)
    if item is None:
        return False
    delete_item(session, item)
    return True


def move_note(session: Session, mailbox_id: int, mid: int, fid: int) -> Saved:
    """Move a note to another folder; it gets a new ``mid``, like every move."""
    item = _note_item(session, mailbox_id, mid)
    if item is None:
        return Saved(problem="missing")
    target = _folder(session, mailbox_id, fid)
    if target is None:
        return Saved(problem="no-folder")
    if target.id != item.folder_id:
        move_item(session, item, target, assign_new_mid=True)
    return Saved(_note_of(session, item), watermark=current_watermark(session, mailbox_id))


def add_note(
    session: Session, mailbox_id: int, fid: int, *, subject: str, body: str, native: int
) -> Item | None:
    """A note with a given stored form (what a Mac or an iPhone would have written): used by the
    dev seed and the tests; ``native`` is 1 (plain text, the iPhone) or 2 (HTML, the Mac)."""
    folder = _folder(session, mailbox_id, fid)
    if folder is None:
        return None
    return create_item(
        session,
        folder=folder,
        message_class=NOTE_CLASS,
        subject=subject,
        native_body_type=native if native in (BODY_PLAIN, BODY_HTML) else BODY_PLAIN,
        body=body,
    )
