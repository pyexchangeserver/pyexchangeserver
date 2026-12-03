"""UpdateItem / CreateItem field policy.

A FieldURI that is not a property of the item -- unknown, another class's, or read-only -- is an
invalid property set for the whole ItemChange (``ErrorInvalidPropertySet``). A valid, writable
property the server has no stored form for is skipped with a WARNING while the rest of the change
applies: macOS sends dozens of fields per save and one without a mapping used to cost the user
every other edit in it. CreateItem likewise stores what it can represent and names the rest.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element as XmlElement

import pytest
import pytest_asyncio

from pyexchangeserver.ews import fielduris
from pyexchangeserver.ews.soap import NS_M
from scenarios.devices import (
    EwsItem,
    World,
    card,
    delete_field,
    mac_update,
    mac_update_ok,
    set_field,
    set_indexed,
    start_world,
)

UPDATE_LOGGER = "pyexchangeserver.ews.operations.updateitem"
CREATE_LOGGER = "pyexchangeserver.ews.operations.createitem"


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    async with start_world(tmp_path / "server") as ready:
        yield ready


def _warnings(caplog: pytest.LogCaptureFixture, logger: str) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.name == logger and r.levelno == logging.WARNING
    ]


def _code(message: XmlElement) -> str:
    code = message.findtext(f"{{{NS_M}}}ResponseCode")
    assert code is not None
    return code


async def _contact(world: World) -> EwsItem:
    await world.iphone.add("Contacts", card({"FirstName": "Ada", "LastName": "Lovelace"}))
    return (await world.mac.items("contacts"))[0]


# --------------------------------------------------------------------------- #
# UpdateItem: valid but unmodelled -> skipped, the rest applies
# --------------------------------------------------------------------------- #


async def test_an_unmodelled_writable_field_is_skipped_and_the_rest_applies(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    contact = await _contact(world)
    with caplog.at_level(logging.WARNING, logger=UPDATE_LOGGER):
        message = await mac_update(
            world.mac,
            contact,
            set_field("contacts:GivenName", "<t:GivenName>Augusta</t:GivenName>"),
            set_field("contacts:Alias", "<t:Alias>secret-alias-value</t:Alias>"),
            set_field("item:Sensitivity", "<t:Sensitivity>Private</t:Sensitivity>"),
        )

    assert message.get("ResponseClass") == "Success"
    (after,) = await world.mac.items("contacts")
    assert after.fields["GivenName"] == "Augusta"  # the mapped edit was not lost
    skipped = _warnings(caplog, UPDATE_LOGGER)
    assert len(skipped) == 2
    assert "skipped unmodelled field" in skipped[0] and "field=contacts:Alias" in skipped[0]
    assert "directive=SetItemField" in skipped[0] and "class=IPM.Contact" in skipped[0]
    assert "field=item:Sensitivity" in skipped[1]
    assert "secret-alias-value" not in caplog.text  # names only, never a value


async def test_a_skipped_delete_and_a_skipped_dictionary_entry(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    contact = await _contact(world)
    with caplog.at_level(logging.WARNING, logger=UPDATE_LOGGER):
        message = await mac_update(
            world.mac,
            contact,
            delete_field("contacts:Alias"),
            set_indexed(
                "contacts:PhoneNumber",
                "Mms",  # a PhoneNumberKeyType the server does not serve
                '<t:PhoneNumbers><t:Entry Key="Mms">1</t:Entry></t:PhoneNumbers>',
            ),
            set_field("contacts:Surname", "<t:Surname>King</t:Surname>"),
        )

    assert message.get("ResponseClass") == "Success"
    assert (await world.mac.items("contacts"))[0].fields["Surname"] == "King"
    lines = _warnings(caplog, UPDATE_LOGGER)
    assert any("directive=DeleteItemField field=contacts:Alias" in line for line in lines)
    assert any("field=contacts:PhoneNumber[Mms]" in line for line in lines)


async def test_the_skip_log_line_is_one_sanitised_line(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    contact = await _contact(world)
    with caplog.at_level(logging.WARNING, logger=UPDATE_LOGGER):
        await mac_update(
            world.mac,
            contact,
            '<t:SetItemField><t:IndexedFieldURI FieldURI="contacts:PhoneNumber" '
            'FieldIndex="Mms&#10;WARNING forged &#133;line"/><t:Contact/></t:SetItemField>',
        )

    (line,) = _warnings(caplog, UPDATE_LOGGER)
    assert "\n" not in line and "\x85" not in line
    assert "field=contacts:PhoneNumber[MmsWARNING_forged_line]" in line


async def test_a_message_edit_with_an_unmodelled_field_still_marks_it_read(
    world: World,
) -> None:
    await world.deliver_mail("Hello")
    (mail,) = await world.mac.items("inbox")
    assert not mail.is_read

    await mac_update_ok(
        world.mac,
        mail,
        set_field("item:Importance", "<t:Importance>High</t:Importance>", element="Message"),
        set_field("message:IsRead", "<t:IsRead>true</t:IsRead>", element="Message"),
    )

    assert (await world.mac.items("inbox"))[0].is_read


# --------------------------------------------------------------------------- #
# UpdateItem: not a property of the item -> the whole change fails
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("directive", "reason"),
    [
        (
            set_field(
                "item:DateTimeReceived",
                "<t:DateTimeReceived>2026-01-01T00:00:00Z</t:DateTimeReceived>",
            ),
            "read_only",
        ),
        (set_field("contacts:HasPicture", "<t:HasPicture>true</t:HasPicture>"), "read_only"),
        (delete_field("item:Size"), "read_only"),
        (set_field("task:Status", "<t:Status>Completed</t:Status>"), "wrong_class"),
        (set_field("calendar:Start", "<t:Start>2026-01-01T00:00:00Z</t:Start>"), "wrong_class"),
        (
            set_field("item:Flag", "<t:Flag><t:FlagStatus>Flagged</t:FlagStatus></t:Flag>"),
            "wrong_class",
        ),
        (set_field("item:NoSuchField", "<t:NoSuchField>x</t:NoSuchField>"), "unknown_field"),
        (delete_field("contacts:NoSuchField"), "unknown_field"),
    ],
)
async def test_read_only_wrong_class_and_unknown_fields_fail_the_whole_change(
    world: World, caplog: pytest.LogCaptureFixture, directive: str, reason: str
) -> None:
    contact = await _contact(world)
    with caplog.at_level(logging.WARNING, logger=UPDATE_LOGGER):
        message = await mac_update(
            world.mac,
            contact,
            set_field("contacts:GivenName", "<t:GivenName>Augusta</t:GivenName>"),
            directive,
        )

    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorInvalidPropertySet"
    (line,) = _warnings(caplog, UPDATE_LOGGER)
    assert "rejected field (ErrorInvalidPropertySet)" in line and f"reason={reason}" in line
    assert (await world.mac.items("contacts"))[0].fields["GivenName"] == "Ada"  # atomic


async def test_a_dictionary_field_on_the_wrong_class_fails_the_change(world: World) -> None:
    await world.deliver_mail("Hello")
    (mail,) = await world.mac.items("inbox")

    message = await mac_update(
        world.mac,
        mail,
        set_indexed(
            "contacts:PhoneNumber",
            "MobilePhone",
            '<t:PhoneNumbers><t:Entry Key="MobilePhone">1</t:Entry></t:PhoneNumbers>',
            element="Message",
        ),
    )

    assert _code(message) == "ErrorInvalidPropertySet"


# --------------------------------------------------------------------------- #
# CreateItem: store what we can, name the rest
# --------------------------------------------------------------------------- #


async def test_create_item_names_the_children_it_dropped(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=CREATE_LOGGER):
        await world.mac.create(
            "Contact",
            "<t:ItemClass>IPM.Contact</t:ItemClass><t:GivenName>Ada</t:GivenName>"
            "<t:Alias>very-secret-alias</t:Alias><t:Comment>very-secret-comment</t:Comment>"
            '<t:PhoneNumbers><t:Entry Key="Mms">1</t:Entry>'
            '<t:Entry Key="MobilePhone">2</t:Entry></t:PhoneNumbers>',
        )

    (on_mac,) = await world.mac.items("contacts")
    assert on_mac.fields["GivenName"] == "Ada"
    (line,) = _warnings(caplog, CREATE_LOGGER)
    assert "dropped unmodelled children" in line and "element=Contact" in line
    assert "Alias" in line and "Comment" in line and "PhoneNumbers[Mms]" in line
    assert "ItemClass" not in line and "MobilePhone" not in line  # not dropped, not noise
    assert "very-secret" not in caplog.text


async def test_create_item_with_nothing_dropped_logs_nothing(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=CREATE_LOGGER):
        await world.mac.create("Contact", "<t:GivenName>Ada</t:GivenName>")
    assert _warnings(caplog, CREATE_LOGGER) == []


# --------------------------------------------------------------------------- #
# The classifier itself
# --------------------------------------------------------------------------- #


def test_classification_by_item_class() -> None:
    classify = fielduris.classify
    assert classify("item:Sensitivity", "IPM.Contact") == "writable"
    assert classify("contacts:Alias", "IPM.Contact") == "writable"
    assert classify("task:Recurrence", "IPM.Task") == "writable"
    assert classify("calendar:EnhancedLocation", "IPM.Appointment") == "writable"
    assert classify("item:Importance", "IPM.Note") == "writable"
    assert classify("item:Size", "IPM.Note") == "read_only"
    assert classify("calendar:IsMeeting", "IPM.Appointment") == "read_only"
    assert classify("task:Status", "IPM.Contact") == "other_class"
    assert classify("item:Flag", "IPM.Task") == "other_class"
    assert classify("item:Flag", "IPM.Note") == "writable"
    assert classify("item:Nope", "IPM.Note") == "unknown"
    assert classify("nonsense", "IPM.Note") == "unknown"
    assert classify("contacts:PhoneNumber", "IPM.Contact", indexed=True) == "writable"
    assert classify("contacts:PhoneNumber", "IPM.Note", indexed=True) == "other_class"
    assert classify("contacts:Nope", "IPM.Contact", indexed=True) == "unknown"


def test_the_read_only_set_only_names_real_properties() -> None:
    known = {uri for family in fielduris._BY_FAMILY.values() for uri in family}
    assert known >= fielduris.READ_ONLY
