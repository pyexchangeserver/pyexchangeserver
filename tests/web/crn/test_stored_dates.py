"""Stored dates the web must read as the EAS/EWS side does."""

from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

import pytest

from pyexchangeserver.web.apps.contacts import model as cm
from pyexchangeserver.web.apps.contacts.vcard import vcard_of

from ..harness import WebFactory
from .conftest import Box
from .test_contacts_model import _set_props
from .web_helpers import box_of, browser_of

UTC_ZONE = ZoneInfo("UTC")
NEW_YORK = ZoneInfo("America/New_York")
TOKYO = ZoneInfo("Asia/Tokyo")

# ---- contact birthdays in every stored spelling --------------------------------------------

SPELLINGS = ("19900517T000000", "1990-05-17T00:00:00.5", "19900517T000000.000Z")


def _contact_with(box: Box, birthday: str, anniversary: str | None = None) -> int:
    saved = box.write(cm.create_contact, cm.ContactInput(first="Ann", last="Lee"))
    assert saved.contact is not None
    props = {cm.BIRTHDAY: birthday}
    if anniversary:
        props[cm.ANNIVERSARY] = anniversary
    _set_props(box, saved.contact.mid, props)
    return saved.contact.mid


@pytest.mark.parametrize("stored", SPELLINGS)
def test_a_birthday_stored_as_an_eas_client_writes_it_shows_and_survives_a_save(
    box: Box, stored: str
) -> None:
    mid = _contact_with(box, stored, stored)
    contact = box.read(cm.get_contact, mid)
    assert contact is not None
    assert contact.birthday == date(1990, 5, 17) and contact.anniversary == date(1990, 5, 17)
    form = cm.input_of(contact)
    assert form.birthday == "1990-05-17"
    saved = box.write(cm.update_contact, mid, contact.change_number, form)
    assert not saved.problem and saved.errors == {}
    again = box.read(cm.get_contact, mid)
    assert again is not None
    assert again.birthday == date(1990, 5, 17) and again.anniversary == date(1990, 5, 17)


def test_the_vcard_export_carries_a_birthday_stored_without_a_zone_letter(box: Box) -> None:
    mid = _contact_with(box, "19900517T000000")
    contact = box.read(cm.get_contact, mid)
    assert contact is not None
    assert "BDAY:1990-05-17\r\n" in vcard_of(cm.ExportedContact(contact, "", ""))


async def test_the_card_shows_a_birthday_stored_without_a_zone_letter(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    mid = _contact_with(box_of(harness), "1990-05-17T00:00:00.5")
    browser = await browser_of(harness)
    text = await (await browser.get(f"/contacts/c/{mid}", htmx=True)).text()
    assert "May 17, 1990" in text
