"""The Notes data class ([MS-ASNOTE]) — Subject, Body, MessageClass, Categories.

Notes ride the same Sync machinery as the other PIM classes, but their element
set and rules are bespoke enough ([MS-ASNOTE] 2.2.2) that they do not fit the
generic :class:`~.flat.FlatDataClass`:

* ``LastModifiedDate`` is server-owned — the server ignores any value in a
  request and always reports the item's own last-modified instant ([MS-ASNOTE]
  2.2.2.4 / R84/R209), so it is projected from ``item.updated_at`` and never
  parsed.
* ``MessageClass`` must be ``IPM.StickyNote`` or ``IPM.StickyNote.*``
  ([MS-ASNOTE] 2.2.2.5); an Add carrying anything else is rejected so the Sync
  layer answers per-command Status 6 (R119).
* Body is offered in the client's requested type: plain text is converted to
  HTML (Type 2, line breaks kept as ``<br>``) or RTF (Type 3, base64, ``\\par``
  line breaks) on demand ([MS-ASNOTE] 2.2.2.1 / R38/R39/R40), choosing among
  several BodyPreferences like every other class (the type matching the stored
  format when listed, else the first the server can produce). The stored body is
  usually plain, but a note created over EWS (e.g. macOS Notes) stores HTML; a
  stored-HTML body is served verbatim for a Type-2 request and converted to
  plain text for a Type-1 request, never re-escaped. Sizes and truncation count
  bytes ([MS-ASAIRS] 2.2.2.20.1).
* ``Categories`` is a nested container ([MS-ASNOTE] 2.2.2.2/2.2.2.3); it follows
  replace-on-omit semantics (an omitted Categories deletes the property, R112),
  while Subject/Body/MessageClass are preserved when a Change omits them
  (R10003/R113). Notes do not participate in airsync:Supported ghosting (a
  Supported element on a Notes Sync is itself an error, R114), so replace-on-omit
  needs no ghosting knobs here.
"""

from __future__ import annotations

import base64
import json

from sqlalchemy.orm import Session

from ...content.textconv import html_to_text, text_to_html
from ...store import Folder, Item, ItemProperty, create_item, touch_item
from ..wbxml import Element
from .datatypes import parse_int
from .email import (
    BASE,
    BodyPreference,
    UnsupportedChangeError,
    _data_element,
    _wire_bytes,
    pick_preference,
)

AIRSYNC = "AirSync"
NS = "Notes"  # the Notes code page ([MS-ASWBXML] page 23)
PT_UNICODE = 0x1F

#: Property-bag key for the Categories list (JSON), keyed like the calendar
#: recurrence blob (leading underscore marks a non-wire container property).
CATEGORIES_KEY = "eas:Notes:_categories"

BODY_PLAIN = 1
BODY_HTML = 2
BODY_RTF = 3


def _valid_message_class(value: str) -> bool:
    """[MS-ASNOTE] 2.2.2.5: MessageClass MUST be ``IPM.StickyNote`` or
    ``IPM.StickyNote.*`` (an arbitrary suffix)."""
    return value == "IPM.StickyNote" or value.startswith("IPM.StickyNote.")


def _to_html(text: str) -> str:
    # <html>…</html> with the line breaks kept, so the suite's IsHTML probe
    # (S01_TC06) matches and a multi-line note does not collapse to one line.
    return text_to_html(text)


def _rtf_escape(text: str) -> str:
    """``text`` as RTF body text: control characters escaped, a line break a ``\\par``, a
    non-ASCII character its ``\\uN?`` form (a signed 16-bit value; ``?`` is the ANSI stand-in)."""
    out: list[str] = []
    for char in text.replace("\r\n", "\n").replace("\r", "\n"):
        if char in "\\{}":
            out.append("\\" + char)
        elif char == "\n":
            out.append("\\par\n")
        elif char == "\t":
            out.append("\\tab ")
        elif ord(char) < 32:
            out.append(f"\\'{ord(char):02x}")
        elif ord(char) < 128:
            out.append(char)
        else:
            units = char.encode("utf-16-le")
            for index in range(0, len(units), 2):
                value = int.from_bytes(units[index : index + 2], "little")
                out.append(f"\\u{value - 65536 if value > 32767 else value}?")
    return "".join(out)


def _to_rtf(text: str) -> str:
    # A minimal RTF envelope. The suite only requires that Type-3 Data is valid base64 of valid
    # text; the escaping keeps line breaks and non-ASCII text intact for a real RTF reader.
    rtf = (
        "{\\rtf1\\ansi\\ansicpg1252\\deff0{\\fonttbl{\\f0 Arial;}}\\f0\\fs20 "
        + _rtf_escape(text)
        + "}"
    )
    return base64.b64encode(rtf.encode("ascii")).decode("ascii")


_NOTE_BODY_TYPES = (BODY_PLAIN, BODY_HTML, BODY_RTF)


class NotesClass:
    """The Notes data class ([MS-ASNOTE])."""

    message_class = "IPM.StickyNote"

    # -- serialization -----------------------------------------------------

    def _body(self, item: Item, prefs: list[BodyPreference]) -> Element:
        stored = item.body or ""
        stored_is_html = (item.native_body_type or BODY_PLAIN) == BODY_HTML
        native = BODY_HTML if stored_is_html else BODY_PLAIN
        # The type the stored body is in when listed, else the first the client listed that notes
        # can give (all of 1/2/3); a client listing nothing usable gets the native type, one that
        # sent no preference at all gets plain text.
        pref = pick_preference(prefs, native, _NOTE_BODY_TYPES)
        req_type = pref.type if pref is not None else (native if prefs else BODY_PLAIN)
        if req_type == BODY_HTML:
            # A stored HTML body is served VERBATIM — never re-wrap/re-escape it
            # (that showed EWS/macOS notes as raw markup on iOS); a stored plain
            # body is wrapped+escaped as before.
            data = stored if stored_is_html else _to_html(stored)
            body_type = BODY_HTML
        else:
            # Plain text of the stored body, for a Type-1 request or the RTF envelope: convert the
            # markup when the stored body is HTML (an EWS-created note, e.g. macOS Notes), else it
            # is already plain.
            plain = html_to_text(stored) if stored_is_html else stored
            if req_type == BODY_RTF:
                data = _to_rtf(plain)
                body_type = BODY_RTF
            else:
                data = plain
                body_type = BODY_PLAIN
        # AirSyncBase counts bytes, not characters ([MS-ASAIRS] 2.2.2.20.1 / 2.2.2.40.2).
        full_size = len(_wire_bytes(data))
        truncation = pref.truncation_size if pref is not None else None
        truncated = truncation is not None and full_size > truncation
        body = Element(BASE, "Body")
        body.add(Element(BASE, "Type", text=str(body_type)))
        body.add(Element(BASE, "EstimatedDataSize", text=str(full_size)))
        body.add(Element(BASE, "Truncated", text="1" if truncated else "0"))
        if not (truncated and pref is not None and pref.all_or_none):
            element = _data_element(data, truncation if truncated else None)
            if element is not None:
                body.add(element)
        return body

    def _categories(self, item: Item) -> list[str]:
        raw = next((p.value_text for p in item.properties if p.prop_key == CATEGORIES_KEY), None)
        return json.loads(raw) if raw else []

    def serialize(self, item: Item, prefs: list[BodyPreference]) -> Element:
        app = Element(AIRSYNC, "ApplicationData")
        app.add(Element(NS, "Subject", text=item.subject))
        app.add(self._body(item, prefs))
        app.add(Element(NS, "MessageClass", text=item.message_class))
        # LastModifiedDate is server-owned (R51/R84): the item's own timestamp,
        # in the compact no-separator form GetNoSeparatorDateTime parses.
        app.add(Element(NS, "LastModifiedDate", text=item.updated_at.strftime("%Y%m%dT%H%M%SZ")))
        categories = self._categories(item)
        if categories:
            container = app.add(Element(NS, "Categories"))
            for name in categories:
                container.add(Element(NS, "Category", text=name))
        return app

    # -- parsing / persistence --------------------------------------------

    def _parse(
        self, app_data: Element
    ) -> tuple[str, str | None, int, str | None, list[str], set[str]]:
        """Parse ApplicationData; ``present`` records which top-level elements
        appeared so update() distinguishes an omitted element (preserved, or
        deleted for Categories) from one sent empty (a clear). LastModifiedDate
        is deliberately not returned — the server ignores the client's value."""
        subject = ""
        body: str | None = None
        native = BODY_PLAIN
        message_class: str | None = None
        categories: list[str] = []
        present: set[str] = set()
        for child in app_data.children:
            if child.tag == "Subject":
                subject = child.text or ""
                present.add("Subject")
            elif child.tag == "MessageClass":
                message_class = child.text or ""
                present.add("MessageClass")
            elif child.tag == "Body":  # AirSyncBase Body
                data = child.find("Data")
                body = data.text if data is not None else None
                type_el = child.find("Type")
                native = parse_int(type_el.text, default=BODY_PLAIN) if type_el is not None else 1
                present.add("Body")
            elif child.tag == "Categories":
                categories = [c.text or "" for c in child.children if c.tag == "Category"]
                present.add("Categories")
        return subject, body, native, message_class, categories, present

    def _set_categories(self, item: Item, categories: list[str]) -> None:
        row = next((p for p in item.properties if p.prop_key == CATEGORIES_KEY), None)
        if categories:
            if row is not None:
                row.value_text = json.dumps(categories)
            else:
                item.properties.append(
                    ItemProperty(
                        prop_key=CATEGORIES_KEY,
                        prop_type=PT_UNICODE,
                        value_text=json.dumps(categories),
                    )
                )
        elif row is not None:
            item.properties.remove(row)

    def create(self, session: Session, folder: Folder, app_data: Element) -> Item | None:
        subject, body, native, message_class, categories, _present = self._parse(app_data)
        message_class = message_class or self.message_class
        if not _valid_message_class(message_class):
            return None  # -> Sync per-command Status 6 (R119)
        properties = []
        if categories:
            properties.append(
                ItemProperty(
                    prop_key=CATEGORIES_KEY, prop_type=PT_UNICODE, value_text=json.dumps(categories)
                )
            )
        return create_item(
            session,
            folder=folder,
            message_class=message_class,
            subject=subject,
            native_body_type=native,
            body=body,
            properties=properties,
        )

    def update(
        self,
        session: Session,
        item: Item,
        app_data: Element,
        supported: object | None = None,
    ) -> None:
        """Apply a Change. Subject/Body/MessageClass are preserved when omitted
        (R113/R10003) and overwritten when present (an empty Subject clears it).
        Categories follows replace-on-omit: present replaces the whole set (a
        removed child is dropped, R10002); omitted deletes the property (R112).
        ``supported`` is ignored — Notes have no ghosting (R114)."""
        subject, body, native, message_class, categories, present = self._parse(app_data)
        if (
            "MessageClass" in present
            and message_class is not None
            and not _valid_message_class(message_class)
        ):
            # A Change may not turn a note into anything else ([MS-ASNOTE] 2.2.2.5) -- refused
            # before anything is applied, like an Add (R119): per-command Status 6.
            raise UnsupportedChangeError(f"not a note class: {message_class!r}")
        if "Subject" in present:
            item.subject = subject
        if "Body" in present:
            item.body = body
            item.native_body_type = native
        if "MessageClass" in present and message_class is not None:
            item.message_class = message_class
        if "Categories" in present:
            self._set_categories(item, categories)
        else:
            self._set_categories(item, [])  # omitted Categories -> delete (R112)
        session.flush()
        touch_item(session, item)


NOTES = NotesClass()
