"""A generic data class for flat property-bag PIM items (Notes, Contacts, Tasks).

The class's scalar fields round-trip through the item property bag keyed
``eas:{namespace}:{tag}``; an optional Subject maps to the promoted
``item.subject``; an optional AirSyncBase Body maps to ``item.body``. Non-flat
classes (Calendar) implement :class:`DataClass` directly instead.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from ...store import Folder, Item, ItemProperty, create_item, touch_item
from ..wbxml import Element
from .datatypes import parse_int
from .email import BASE, BodyPreference, _serialize_body

AIRSYNC = "AirSync"
PT_UNICODE = 0x1F


@dataclass(slots=True)
class Field:
    ns: str
    tag: str

    @property
    def key(self) -> str:
        return f"eas:{self.ns}:{self.tag}"


@dataclass(slots=True)
class FlatDataClass:
    message_class: str
    fields: list[Field]
    has_body: bool = True
    subject: Field | None = None
    #: Tags exempt from replace-semantics deletion when omitted from a Change:
    #: contacts:Picture by spec ([MS-ASCMD] R878 keeps Body/Data/Picture
    #: unchanged when absent), and FileAs by Exchange's observed behavior —
    #: MSASCMD_S19_TC39 dereferences the item by its original FileAs right
    #: after a JobTitle-only Change even though [MS-ASCNTC] marks it ghostable.
    keep_on_omit: frozenset[str] = frozenset()
    _by_tag: dict[str, Field] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self._by_tag = {f.tag: f for f in self.fields}

    def serialize(self, item: Item, prefs: list[BodyPreference]) -> Element:
        app = Element(AIRSYNC, "ApplicationData")
        if self.subject is not None:
            app.add(Element(self.subject.ns, self.subject.tag, text=item.subject))
        values = {p.prop_key: p.value_text for p in item.properties}
        for f in self.fields:
            value = values.get(f.key)
            if value is not None:
                app.add(Element(f.ns, f.tag, text=value))
        if self.has_body:
            # A calendar item, contact or task has no MIME: its notes are served in a text type.
            app.add(_serialize_body(item, prefs, mail=False))
            app.add(Element(BASE, "NativeBodyType", text=str(item.native_body_type or 1)))
        return app

    def _parse(self, app_data: Element) -> tuple[str, str | None, int, dict[str, str], set[str]]:
        """Parse ApplicationData; ``present`` records which top-level elements
        appeared ("Subject", "Body"), so update() can distinguish an omitted
        element (deleted, or preserved when ghosted) from one sent empty (clear)."""
        subject = ""
        body: str | None = None
        native = 1
        properties: dict[str, str] = {}
        present: set[str] = set()
        for child in app_data.children:
            if self.subject is not None and child.tag == self.subject.tag:
                subject = child.text or ""
                present.add("Subject")
            elif child.tag == "Body":  # AirSyncBase Body
                data = child.find("Data")
                body = data.text if data is not None else None
                type_el = child.find("Type")
                native = parse_int(type_el.text, default=1) if type_el is not None else 1
                present.add("Body")
            elif child.tag in self._by_tag:
                properties[self._by_tag[child.tag].key] = child.text or ""
        return subject, body, native, properties, present

    def _properties(self, values: dict[str, str]) -> list[ItemProperty]:
        return [
            ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
            for key, value in values.items()
        ]

    def create(self, session: Session, folder: Folder, app_data: Element) -> Item:
        subject, body, native, values, _present = self._parse(app_data)
        return create_item(
            session,
            folder=folder,
            message_class=self.message_class,
            subject=subject,
            native_body_type=native,
            body=body,
            properties=self._properties(values),
        )

    def update(
        self,
        session: Session,
        item: Item,
        app_data: Element,
        supported: Sequence[str] | None = None,
    ) -> None:
        """Apply a Change with replace semantics ([MS-ASCMD] 2.2.3.24 / R879):
        an in-schema property absent from the Change is actively deleted from
        the item, unless it is ghosted. Ghosting follows the airsync:Supported
        rules ([MS-ASCMD] 2.2.3.184, R5906/R5907): ``supported=None`` (client
        sent no Supported element on the priming Sync) ghosts nothing; an empty
        sequence ghosts every ghostable element; a non-empty sequence makes
        exactly the listed tags non-ghosted and preserves the rest.

        airsyncbase:Body is exempt: R878 carves Body/Data/Picture out of
        replace semantics entirely — omitted means unchanged, never deleted
        (MSASCMD_S19_TC27 pins Body surviving a FileAs-only contact Change)."""

        def replaces(tag: str) -> bool:
            # Whether an absent `tag` is deleted (True) or ghosted/kept (False).
            if tag in self.keep_on_omit:
                return False
            return True if supported is None else tag in supported

        subject, body, native, values, present = self._parse(app_data)
        if "Subject" in present:
            item.subject = subject
        elif self.subject is not None and replaces(self.subject.tag):
            item.subject = ""
        if "Body" in present:
            item.body = body
            item.native_body_type = native
        # Property bag: overwrite rows whose keys the Change carried (updating
        # value_text in place keeps UNIQUE(item_id, prop_key) intact), insert
        # the new ones, and delete non-ghosted rows the Change omitted.
        existing = {p.prop_key: p for p in item.properties}
        for key, value in values.items():
            row = existing.get(key)
            if row is not None:
                row.value_text = value
            else:
                item.properties.append(
                    ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
                )
        for f in self.fields:
            row = existing.get(f.key)
            if row is not None and f.key not in values and replaces(f.tag):
                item.properties.remove(row)
        session.flush()
        touch_item(session, item)
