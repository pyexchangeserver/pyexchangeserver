"""A birthday stored as an instant after noon UTC on 9999-12-31 is the date
31 Dec 9999 (the "next day" rule has no next day to go to), not an OverflowError, on the web page,
the vCard export and EWS GetItem."""

from __future__ import annotations

from datetime import UTC, date, datetime

from pyexchangeserver.ews import fieldmaps as ews
from pyexchangeserver.web.apps.contacts import model as m
from pyexchangeserver.web.apps.contacts.vcard import vcard_of

from ..harness import WebFactory
from .conftest import Box, World
from .test_contacts_model import _set_props
from .web_helpers import box_of, browser_of

LAST = "9999-12-31T13:00:00.000Z"


def _contact(box: Box) -> int:
    saved = box.write(m.create_contact, m.ContactInput(first="Ann", last="Lee"))
    assert saved.contact is not None
    _set_props(box, saved.contact.mid, {m.BIRTHDAY: LAST})
    return saved.contact.mid


def test_the_calendar_date_of_the_last_afternoon_is_the_last_day() -> None:
    assert m.calendar_date(LAST) == date(9999, 12, 31)
    assert ews.calendar_date(datetime(9999, 12, 31, 13, 0, tzinfo=UTC)) == date(9999, 12, 31)


def test_the_vcard_of_such_a_contact_says_the_last_day(box: Box) -> None:
    contact = box.read(m.get_contact, _contact(box))
    assert contact is not None and contact.birthday == date(9999, 12, 31)
    assert "BDAY:9999-12-31\r\n" in vcard_of(m.ExportedContact(contact, "", ""))


async def test_the_web_card_opens(make_web: WebFactory) -> None:
    harness = await make_web()
    mid = _contact(box_of(harness))
    browser = await browser_of(harness)
    response = await browser.get(f"/contacts/c/{mid}", htmx=True)
    assert response.status == 200
    assert "December 31, 9999" in await response.text()
    assert (await browser.get(f"/contacts/c/{mid}/vcard")).status == 200


async def test_ews_get_item_answers_for_it(world: World) -> None:
    _contact(world.box)
    (item,) = await world.mac.items("contacts")
    assert item.node.findtext(
        "{http://schemas.microsoft.com/exchange/services/2006/types}Birthday"
    ) == ("9999-12-31T00:00:00Z")
