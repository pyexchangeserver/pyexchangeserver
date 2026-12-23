"""The Contacts data class ([MS-ASCNTC]) — scalar fields plus containers.

The scalar surface (Contacts + Contacts2 namespaces, plus the AirSyncBase Body
that carries the contact's notes and honors BodyPreference/truncation) rides the
generic :class:`~.flat.FlatDataClass`. Layered on top here are the two nested
container elements the flat model cannot express — ``Categories``/``Category``
and ``Children``/``Child`` ([MS-ASCNTC] 2.2.2.17.1/2.2.2.18.2) — and the
Picture guard: a Picture element over 48 KB of base64 content, or one that
isn't well-formed base64, is rejected so the Sync layer answers per-command
Status 6 ([MS-ASCNTC] 2.2.2.51 / R384) — the bag is shared verbatim with the
EWS read bridge (:mod:`pyexchangeserver.ews.serializers`), so malformed
content must never be admitted on write. The guard applies on BOTH Add
(:meth:`ContactsClass.create`, returning ``None``) and Change
(:meth:`ContactsClass.update`, raising :class:`~.email.UnsupportedChangeError`)
— a Change carrying ``<Picture>`` reaches the same shared
``eas:Contacts:Picture`` bag as an Add, over the generic
:class:`~.flat.FlatDataClass` Change path (which has no field-specific
validation of its own), so leaving Change unguarded would let a client bypass
the ceiling and well-formedness check on every SUBSEQUENT edit of an existing
contact — the common case, not the exception. A Change that OMITS
``<Picture>`` is unaffected (``keep_on_omit`` below ghosts it — ``update()``
validates only when the element is actually present); an explicitly empty
``<Picture/>`` is the "clear the photo" signal and needs no
validation (empty is always in-bounds and trivially valid base64) -- unless the
photo is one the device was never given (next). Line-wrapped
base64 (xs:base64Binary's lexical space permits whitespace between quartets;
MIME's 76-column wrapping is a common, fully conformant instance) is
normalized — whitespace stripped — before either check, and the NORMALIZED
text is what gets stored, so PICTURE_MAX_BASE64 measures actual photo content
rather than line breaks, and every later reader gets whitespace-free base64.
:func:`normalize_picture_base64` and :func:`valid_picture_base64` are the one
shared definition of both rules; the EWS contact-photo bridge's write side
(:func:`pyexchangeserver.ews.operations.createattachment._store_contact_photo`)
imports and applies the normalization and well-formedness rules too, so the three surfaces —
which share the same bag — agree on what a well-formed photo is. They differ on size: a device
may not SEND over PICTURE_MAX_BASE64, EWS accepts up to EWS_PHOTO_MAX_BASE64 (macOS Contacts
sets photos far over 48 KB), and :meth:`ContactsClass.serialize` withholds a photo over
PICTURE_MAX_BASE64: the device is told the contact has none. An iPhone sends the whole card with
every edit, so it will say so too, and :meth:`ContactsClass.update` does not take that for "clear
the photo". The read side
(:func:`pyexchangeserver.ews.serializers._decode_contact_photo`) normalizes
the same way before decoding (so a wrapped-but-valid legacy row still reads
as a photo) and still degrades a genuinely undecodable bag to "no photo"
rather than raising.

Containers store as a JSON list in the property bag and follow the same
replace/ghosting rules as the scalar fields: a Change that carries the container
replaces the whole set, one that omits it deletes the property unless the
container tag is ghosted (airsync:Supported, [MS-ASCMD] 2.2.3.184) — so both
survive an AssistantName-only Change primed with Supported (S01_TC02, R177/R188).
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from sqlalchemy.orm import Session

from ... import contactfields
from ...store import Folder, Item, ItemProperty, touch_item
from ...store.properties import apply_property_changes
from ..wbxml import Element
from .email import BodyPreference, UnsupportedChangeError
from .flat import Field, FlatDataClass

NS = "Contacts"
NS2 = "Contacts2"
PT_UNICODE = 0x1F

# The picture rules (the two limits and the base64 checks) are shared with EWS and the web UI:
# they live in :mod:`pyexchangeserver.contactfields` and stay importable here.
PICTURE_KEY = f"eas:{NS}:Picture"
PICTURE_MAX_BASE64 = contactfields.PICTURE_MAX_BASE64
EWS_PHOTO_MAX_BASE64 = contactfields.EWS_PHOTO_MAX_BASE64
normalize_picture_base64 = contactfields.normalize_picture_base64
valid_picture_base64 = contactfields.valid_picture_base64


CATEGORIES_KEY = "eas:Contacts:_categories"
CHILDREN_KEY = "eas:Contacts:_children"

# Contacts code page ([MS-ASWBXML] page 1). The full scalar surface the suite's
# default-contact helper (MS-ASCNTC TestSuiteBase.SetContactProperties) round-
# trips; Categories/Children/Body are handled as containers, not scalars.
_TAGS = (
    "Alias",
    "Anniversary",
    "AssistantName",
    "AssistantPhoneNumber",
    "Birthday",
    "BusinessAddressCity",
    "BusinessAddressCountry",
    "BusinessAddressPostalCode",
    "BusinessAddressState",
    "BusinessAddressStreet",
    "BusinessFaxNumber",
    "BusinessPhoneNumber",
    "Business2PhoneNumber",
    "CarPhoneNumber",
    "CompanyName",
    "Department",
    "Email1Address",
    "Email2Address",
    "Email3Address",
    "FileAs",
    "FirstName",
    "HomeAddressCity",
    "HomeAddressCountry",
    "HomeAddressPostalCode",
    "HomeAddressState",
    "HomeAddressStreet",
    "HomeFaxNumber",
    "HomePhoneNumber",
    "Home2PhoneNumber",
    "JobTitle",
    "LastName",
    "MiddleName",
    "MobilePhoneNumber",
    "OfficeLocation",
    "OtherAddressCity",
    "OtherAddressCountry",
    "OtherAddressPostalCode",
    "OtherAddressState",
    "OtherAddressStreet",
    "PagerNumber",
    "Picture",
    "RadioPhoneNumber",
    "Spouse",
    "Suffix",
    "Title",
    "WebPage",
    "YomiCompanyName",
    "YomiFirstName",
    "YomiLastName",
)

# Contacts2 code page ([MS-ASWBXML] page 12).
_TAGS2 = (
    "AccountName",
    "CompanyMainPhone",
    "CustomerId",
    "GovernmentId",
    "IMAddress",
    "IMAddress2",
    "IMAddress3",
    "ManagerName",
    "MMS",
    "NickName",
)

_FLAT = FlatDataClass(
    message_class="IPM.Contact",
    subject=None,
    has_body=True,
    fields=[Field(NS, tag) for tag in _TAGS] + [Field(NS2, tag) for tag in _TAGS2],
    # Picture and FileAs are exempt from replace-on-omit ([MS-ASCMD] R878 keeps
    # Picture/Body; Exchange also anchors on FileAs — see flat.FlatDataClass).
    keep_on_omit=frozenset({"FileAs", "Picture"}),
)


def _withheld(picture: str | None) -> bool:
    """Whether a stored photo is one a device is not given (:meth:`ContactsClass.serialize`)."""
    return len(picture or "") > PICTURE_MAX_BASE64


def _parse_container(app_data: Element, container_tag: str, child_tag: str) -> list[str] | None:
    """The container's child values, or None when the container is absent."""
    node = app_data.find(container_tag)
    if node is None:
        return None
    return [child.text or "" for child in node.children if child.tag == child_tag]


class ContactsClass:
    """The Contacts data class ([MS-ASCNTC]): flat scalars + nested containers."""

    def _emit_container(
        self, app: Element, item: Item, container_tag: str, child_tag: str, key: str
    ) -> None:
        raw = next((p.value_text for p in item.properties if p.prop_key == key), None)
        values = json.loads(raw) if raw else []
        if not values:
            return
        container = app.add(Element(NS, container_tag))
        for value in values:
            container.add(Element(NS, child_tag, text=value))

    def serialize(self, item: Item, prefs: list[BodyPreference]) -> Element:
        app = _FLAT.serialize(item, prefs)
        # [MS-ASCNTC] 2.2.2.58: the Picture MUST NOT exceed 48 KB of base64 content. A photo
        # a Mac set over EWS can be far larger; a client handed one it may not store rejects
        # or drops the contact, so the rest of the contact is served and the photo is not. It is
        # served EMPTY, not left out: a Picture that is not there means "unchanged" ([MS-ASCMD]
        # 2.2.3.24), and a device that holds an older, smaller one would keep it and write it back
        # over the new one with its next edit.
        picture = app.find("Picture")
        if picture is not None and _withheld(picture.text):
            picture.text = ""
        self._emit_container(app, item, "Categories", "Category", CATEGORIES_KEY)
        self._emit_container(app, item, "Children", "Child", CHILDREN_KEY)
        return app

    def create(self, session: Session, folder: Folder, app_data: Element) -> Item | None:
        picture = app_data.find("Picture")
        if picture is not None and picture.text:
            normalized = normalize_picture_base64(picture.text)
            # PICTURE_MAX_BASE64 (R384) bounds the base64 CONTENT itself, so
            # the ceiling is measured on the normalized (whitespace-stripped)
            # form — a client's line-wrapped payload near the limit must not
            # be penalized for line breaks that carry no photo bytes.
            oversized = len(normalized) > PICTURE_MAX_BASE64
            if oversized or not valid_picture_base64(normalized):
                return None  # -> Sync per-command Status 6 (R384; malformed base64 too)
            # Store the normalized form: every later reader (this class's own
            # serialize() via _FLAT, and the EWS contact-photo bridge) then
            # gets whitespace-free base64 unconditionally.
            picture.text = normalized
        item = _FLAT.create(session, folder, app_data)
        for container_tag, child_tag, key in (
            ("Categories", "Category", CATEGORIES_KEY),
            ("Children", "Child", CHILDREN_KEY),
        ):
            values = _parse_container(app_data, container_tag, child_tag)
            if values:
                item.properties.append(
                    ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=json.dumps(values))
                )
        session.flush()
        return item

    def _set_container(self, item: Item, key: str, values: list[str]) -> None:
        row = next((p for p in item.properties if p.prop_key == key), None)
        if values:
            if row is not None:
                row.value_text = json.dumps(values)
            else:
                item.properties.append(
                    ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=json.dumps(values))
                )
        elif row is not None:
            item.properties.remove(row)

    def _container_update(
        self,
        item: Item,
        app_data: Element,
        container_tag: str,
        child_tag: str,
        key: str,
        supported: Sequence[str] | None,
    ) -> None:
        values = _parse_container(app_data, container_tag, child_tag)
        if values is not None:
            self._set_container(item, key, values)  # sent -> replace whole set
        elif supported is None or container_tag in supported:
            self._set_container(item, key, [])  # omitted and not ghosted -> delete

    def update(
        self,
        session: Session,
        item: Item,
        app_data: Element,
        supported: Sequence[str] | None = None,
    ) -> None:
        """Apply a Change, including :meth:`create`'s Picture guard.

        A Change that OMITS ``<Picture>`` is unaffected here — ``Picture`` is
        in ``keep_on_omit``, so :func:`_FLAT.update` ghosts (keeps) the
        existing bag untouched, same as before this guard existed. An
        explicitly empty ``<Picture/>`` is the "clear the photo"
        signal (stored as ``""``, which every reader treats as no
        photo) and is left alone — empty is always in-bounds and trivially
        valid base64, so validating it would be a no-op at best. The
        exception is a photo the device was never given (:func:`_withheld`):
        the device only repeats what it was told, so the photo stays.

        A Change that CARRIES non-empty Picture text is validated exactly
        like :meth:`create`'s guard, and BEFORE any mutation — normalize,
        then reject on oversize or malformed base64 by raising
        :class:`~.email.UnsupportedChangeError`, which the Sync command layer
        (:mod:`pyexchangeserver.eas.commands.sync`) converts to a per-command
        Change Status 6 and applies nothing (the same contract the draft
        Change path in :mod:`.email` uses — ``update()`` has no ``None``
        return like :meth:`create` does for Add). Accepted text is normalized
        (whitespace stripped) in place on ``app_data`` before delegating to
        :func:`_FLAT.update`, so the stored value — and everything
        :func:`_FLAT.update` derives from re-parsing the same element — is
        always the normalized form.
        """
        picture = app_data.find("Picture")
        if picture is not None and picture.text:
            normalized = normalize_picture_base64(picture.text)
            # PICTURE_MAX_BASE64 (R384) bounds the base64 CONTENT itself, so
            # the ceiling is measured on the normalized (whitespace-stripped)
            # form — see :meth:`create`.
            oversized = len(normalized) > PICTURE_MAX_BASE64
            if oversized or not valid_picture_base64(normalized):
                raise UnsupportedChangeError("Picture over 48 KB or not well-formed base64")
            picture.text = normalized
        before = {p.prop_key: p.value_text for p in item.properties}
        if picture is not None and not picture.text and _withheld(before.get(PICTURE_KEY)):
            app_data.children.remove(picture)
        _FLAT.update(session, item, app_data, supported)  # scalars + Body + ghosting
        if app_data.find("FileAs") is None:
            # A rename that states no FileAs (the iPhone's) moves the FileAs and DisplayName an
            # EWS client reads when they were the ones the old name parts gave.
            after = {p.prop_key: p.value_text for p in item.properties}
            file_as = contactfields.renamed_file_as(before, after)
            if file_as is not None:
                apply_property_changes(item, {contactfields.FILE_AS: file_as or None})
        self._container_update(item, app_data, "Categories", "Category", CATEGORIES_KEY, supported)
        self._container_update(item, app_data, "Children", "Child", CHILDREN_KEY, supported)
        session.flush()
        touch_item(session, item)


CONTACTS = ContactsClass()
