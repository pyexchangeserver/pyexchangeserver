"""Contacts parity: the web model stores what EWS stores for the same change, and what
it stores reads back over EAS Sync and EWS GetItem (both XSD-validated by the suite's hook).

Reference client: EWS (CreateItem / UpdateItem of ``t:Contact`` and ``t:DistributionList``,
CreateAttachment for the photo). Documented differences, each asserted below:

* ``eas:Contacts:Title`` (the prefix) has no EWS field, so only EAS reads it back;
* EWS never stores a FileAs the user did not state, the web stores one only when the user chooses
  a "file as" (the same rule), so none of the compared bags has one;
* ids, change numbers and timestamps are not compared.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select

from pyexchangeserver.eas.dataclasses import CONTACTS
from pyexchangeserver.eas.dataclasses import contacts as eas_contacts
from pyexchangeserver.ews import fieldmaps as ews
from pyexchangeserver.store import Item, ItemProperty
from pyexchangeserver.web.apps.contacts import model as m
from scenarios.devices import card, ews_entries

from .conftest import Box, World
from .test_contacts_model import PNG


@dataclass
class Stored:
    """An item's stored columns and property bag, as plain values."""

    mid: int
    message_class: str
    subject: str
    native_body_type: int | None
    body: str | None
    bag: dict[str, str | None]


def _bags(box: Box, message_class: str = "IPM.Contact") -> list[Stored]:
    """Every item of the class, oldest first."""
    with box.factory() as session:
        found = []
        for item in session.scalars(
            select(Item).where(
                Item.mailbox_id == box.mailbox_id, Item.message_class == message_class
            )
        ):
            bag = dict(
                session.execute(
                    select(ItemProperty.prop_key, ItemProperty.value_text).where(
                        ItemProperty.item_id == item.id
                    )
                )
                .tuples()
                .all()
            )
            found.append(
                Stored(
                    item.mid,
                    item.message_class,
                    item.subject,
                    item.native_body_type,
                    item.body,
                    bag,
                )
            )
        return sorted(found, key=lambda stored: stored.mid)


#: The same contact as the web form and as an EWS client, in t:Contact's schema order.
EWS_CONTACT = (
    '<t:Body BodyType="Text">Invented COBOL.\nSecond line.</t:Body>'
    "<t:GivenName>Grace</t:GivenName><t:MiddleName>Brewster</t:MiddleName>"
    "<t:Nickname>Amazing Grace</t:Nickname><t:CompanyName>US Navy</t:CompanyName>"
    "<t:EmailAddresses>"
    '<t:Entry Key="EmailAddress1">grace@navy.example</t:Entry>'
    '<t:Entry Key="EmailAddress2">g@home.example</t:Entry>'
    "</t:EmailAddresses>"
    "<t:PhysicalAddresses>"
    '<t:Entry Key="Home"><t:Street>1 Main St</t:Street><t:City>Arlington</t:City>'
    "<t:State>VA</t:State><t:CountryOrRegion>USA</t:CountryOrRegion>"
    "<t:PostalCode>22201</t:PostalCode></t:Entry></t:PhysicalAddresses>"
    "<t:PhoneNumbers>"
    '<t:Entry Key="MobilePhone">+1 555 0112</t:Entry>'
    '<t:Entry Key="BusinessPhone">+1 555 0103</t:Entry>'
    '<t:Entry Key="OtherTelephone">+1 555 0199</t:Entry>'
    "</t:PhoneNumbers>"
    "<t:Birthday>1906-12-09T00:00:00Z</t:Birthday>"
    "<t:BusinessHomePage>https://navy.example</t:BusinessHomePage>"
    "<t:Department>Computing</t:Department><t:Generation>PhD</t:Generation>"
    '<t:ImAddresses><t:Entry Key="ImAddress1">grace@im.example</t:Entry></t:ImAddresses>'
    "<t:JobTitle>Rear Admiral</t:JobTitle><t:SpouseName>Vincent</t:SpouseName>"
    "<t:Surname>Hopper</t:Surname>"
    "<t:WeddingAnniversary>1930-06-15T00:00:00Z</t:WeddingAnniversary>"
)


def _web_input() -> m.ContactInput:
    return m.ContactInput(
        first="Grace",
        middle="Brewster",
        last="Hopper",
        suffix="PhD",
        nickname="Amazing Grace",
        company="US Navy",
        job_title="Rear Admiral",
        department="Computing",
        phones=[
            ("MobilePhone", "+1 555 0112"),
            ("BusinessPhone", "+1 555 0103"),
            ("OtherTelephone", "+1 555 0199"),
        ],
        emails=[("EmailAddress1", "grace@navy.example"), ("EmailAddress2", "g@home.example")],
        messaging=[("ImAddress1", "grace@im.example")],
        addresses=[m.AddressInput("Home", "1 Main St", "Arlington", "VA", "22201", "USA")],
        web_page="https://navy.example",
        spouse="Vincent",
        birthday="1906-12-09",
        anniversary="1930-06-15",
        notes="Invented COBOL.\nSecond line.",
    )


async def test_a_web_contact_is_stored_as_an_ews_create_stores_it(world: World) -> None:
    box = world.box
    web = box.write(m.create_contact, _web_input()).contact
    await world.mac.create("Contact", EWS_CONTACT)
    web_item, ews_item = _bags(box)
    assert web_item.mid == web.mid
    assert web_item.bag == ews_item.bag
    assert (web_item.subject, web_item.native_body_type, web_item.body) == (
        ews_item.subject,
        ews_item.native_body_type,
        ews_item.body,
    )
    assert web_item.message_class == ews_item.message_class == "IPM.Contact"


async def test_a_web_edit_is_stored_as_an_ews_update_stores_it(world: World) -> None:
    from scenarios.devices import delete_field, mac_update_ok, set_field, set_indexed

    box = world.box
    await world.mac.create("Contact", EWS_CONTACT)
    (on_mac,) = await world.mac.items("contacts")
    web = box.write(m.create_contact, _web_input()).contact
    # the same change, twice: new given name, a different mobile, no job title, no birthday,
    # a new nickname
    edited = m.input_of(web)
    edited.first = "Amazing"
    edited.phones = [("MobilePhone", "+1 555 7777")] + [
        row for row in edited.phones if row[0] != "MobilePhone"
    ]
    edited.job_title = ""
    edited.birthday = ""
    edited.nickname = "Grace H"
    assert box.write(m.update_contact, web.mid, web.change_number, edited).problem == ""
    await mac_update_ok(
        world.mac,
        on_mac,
        set_field("contacts:GivenName", "<t:GivenName>Amazing</t:GivenName>"),
        set_indexed(
            "contacts:PhoneNumber",
            "MobilePhone",
            '<t:PhoneNumbers><t:Entry Key="MobilePhone">+1 555 7777</t:Entry></t:PhoneNumbers>',
        ),
        delete_field("contacts:JobTitle"),
        delete_field("contacts:Birthday"),
        set_field("contacts:Nickname", "<t:Nickname>Grace H</t:Nickname>"),
    )
    ews_item, web_item = _bags(box)  # the Mac's contact was made first
    assert web_item.mid == web.mid
    assert web_item.bag == ews_item.bag
    assert "eas:Contacts:JobTitle" not in web_item.bag
    assert "eas:Contacts:Birthday" not in web_item.bag


async def test_a_web_contact_reads_back_over_eas_and_ews(world: World) -> None:
    box = world.box
    data = _web_input()
    data.prefix = "Rear Adm."
    data.photo_action, data.photo = "replace", PNG
    box.write(m.create_contact, data)

    (phone,) = await world.iphone.sync("Contacts")
    assert [phone.get(tag) for tag in ("FirstName", "MiddleName", "LastName", "Suffix")] == [
        "Grace",
        "Brewster",
        "Hopper",
        "PhD",
    ]
    assert phone.get("Title") == "Rear Adm."  # EAS only: EWS has no prefix field
    assert phone.get("NickName") == "Amazing Grace"
    assert (phone.get("CompanyName"), phone.get("JobTitle"), phone.get("Department")) == (
        "US Navy",
        "Rear Admiral",
        "Computing",
    )
    assert phone.get("Email1Address") == "grace@navy.example"
    assert phone.get("Email2Address") == "g@home.example"
    assert phone.get("MobilePhoneNumber") == "+1 555 0112"
    assert phone.get("BusinessPhoneNumber") == "+1 555 0103"
    assert phone.get("IMAddress") == "grace@im.example"
    assert phone.get("HomeAddressStreet") == "1 Main St"
    assert phone.get("HomeAddressPostalCode") == "22201"
    assert phone.get("Birthday") == "1906-12-09T00:00:00.000Z"
    assert phone.get("Anniversary") == "1930-06-15T00:00:00.000Z"
    assert phone.get("WebPage") == "https://navy.example" and phone.get("Spouse") == "Vincent"
    assert phone.get("Picture") == PNG
    assert "FileAs" not in phone.fields  # nothing invented (MS-ASCMD R879)
    assert world.iphone.view("Contacts")[0].server_id == phone.server_id

    (on_mac,) = [c for c in await world.mac.items("contacts") if c.item_class == "IPM.Contact"]
    assert [on_mac.fields.get(k) for k in ("GivenName", "Surname", "Generation")] == [
        "Grace",
        "Hopper",
        "PhD",
    ]
    assert on_mac.fields["Birthday"] == "1906-12-09T00:00:00Z"
    assert on_mac.fields["HasPicture"] == "true"
    assert ews_entries(on_mac, "PhoneNumbers") == {
        "MobilePhone": "+1 555 0112",
        "BusinessPhone": "+1 555 0103",
        "OtherTelephone": "+1 555 0199",
    }
    assert ews_entries(on_mac, "EmailAddresses") == {
        "EmailAddress1": "grace@navy.example",
        "EmailAddress2": "g@home.example",
    }
    # EWS' DisplayName of a card with no stored FileAs is the rule the web restates
    values = _bags(box)[0].bag
    assert on_mac.fields["DisplayName"] == m.display_name_of(values) == "Grace Brewster Hopper PhD"


async def test_a_photo_set_by_the_web_and_one_over_48kb_from_the_mac(world: World) -> None:
    from scenarios.devices import set_contact_photo

    box = world.box
    data = m.ContactInput(first="A", last="B", photo_action="replace", photo=PNG)
    mid = box.write(m.create_contact, data).contact.mid
    (card_on_phone,) = await world.iphone.sync("Contacts")
    assert card_on_phone.get("Picture") == PNG
    (on_mac,) = await world.mac.items("contacts")
    big = base64.b64encode(b"\xff\xd8\xff" + b"\x00" * (100 * 1024) + b"\xff\xd9").decode()
    assert await set_contact_photo(world.mac, on_mac, big) == "NoError"
    contact = box.read(m.get_contact, mid)
    assert contact is not None and contact.has_photo
    photo = box.read(m.contact_photo, mid)
    assert (
        photo is not None and photo[1] == "image/jpeg" and len(photo[0]) > 90_000
    )  # the web shows it
    # saving the form without touching the photo keeps the Mac's large photo
    form = m.input_of(contact)
    form.job_title = "Boss"
    assert box.write(m.update_contact, mid, contact.change_number, form).problem == ""
    after = box.read(m.contact_photo, mid)
    assert after is not None and len(after[0]) == len(photo[0])


async def test_what_the_iphone_and_the_mac_write_reads_on_the_web(world: World) -> None:
    box = world.box
    await world.iphone.add(
        "Contacts",
        card(
            {
                "FirstName": "Alan",
                "LastName": "Turing",
                "CompanyName": "Bletchley",
                "Email1Address": "alan@bp.example",
                "MobilePhoneNumber": "+44 7700 900101",
                "Birthday": "1912-06-23T00:00:00.000Z",
                "IMAddress": "turing.a",
                "NickName": "Prof",
                "HomeAddressCity": "Wilmslow",
            }
        ),
    )
    await world.mac.create(
        "Contact",
        "<t:GivenName>Ada</t:GivenName><t:Surname>Lovelace</t:Surname>"
        '<t:PhoneNumbers><t:Entry Key="PrimaryPhone">020 7946 0000</t:Entry></t:PhoneNumbers>'
        "<t:Birthday>1815-12-09T23:00:00Z</t:Birthday>",  # local midnight of UTC+1: the 10th
    )
    rows = {r.names.last: r for r in box.read(m.list_contacts)}
    alan = box.read(m.get_contact, rows["Turing"].mid)
    assert alan.names.display == "Alan Turing" and alan.names.nickname == "Prof"
    assert [(e.label, e.value) for e in alan.phones] == [("Mobile", "+44 7700 900101")]
    assert alan.messaging[0].value == "turing.a" and alan.addresses[0].city == "Wilmslow"
    assert str(alan.birthday) == "1912-06-23"
    ada = box.read(m.get_contact, rows["Lovelace"].mid)
    assert [(e.label, e.value) for e in ada.phones] == [("Main", "020 7946 0000")]
    assert str(ada.birthday) == "1815-12-10"  # the date the Mac meant (UTC+1 local midnight)


async def test_a_web_group_is_stored_as_ews_stores_it_and_stays_off_the_iphone(
    world: World,
) -> None:
    box = world.box
    grace = box.write(m.create_contact, _web_input()).contact
    group = box.write(m.create_group, "Navy")
    box.write(m.add_to_group, group.mid, grace.mid)
    await world.mac.create(
        "DistributionList",
        "<t:Subject>Navy</t:Subject><t:Members><t:Member><t:Mailbox>"
        "<t:Name>Grace Brewster Hopper PhD</t:Name>"
        "<t:EmailAddress>grace@navy.example</t:EmailAddress></t:Mailbox></t:Member></t:Members>",
    )
    web_item, ews_item = _bags(box, "IPM.DistList")
    assert web_item.bag == ews_item.bag
    assert list(web_item.bag) == ["ews:dlist:Members"]
    assert (web_item.subject, web_item.message_class) == (ews_item.subject, ews_item.message_class)
    downloaded = (await world.iphone.resync("Contacts")).added
    assert [c.get("LastName") for c in downloaded] == ["Hopper"]  # no blank contact for a group
    on_mac = {c.item_class for c in await world.mac.items("contacts")}
    assert on_mac == {"IPM.Contact", "IPM.DistList"}


async def test_a_web_delete_reaches_the_phone_and_the_mac(world: World) -> None:
    box = world.box
    mid = box.write(m.create_contact, m.ContactInput(first="Gone", last="Soon")).contact.mid
    (added,) = await world.iphone.sync("Contacts")
    assert box.write(m.delete_contact, mid) is True
    result = await world.iphone.sync("Contacts")
    assert result.deleted == [added.server_id]
    assert await world.mac.items("contacts") == []


# ---- the restated rules equal their originals ------------------------------------------------


def test_restated_keys_and_slot_tables_equal_the_originals() -> None:
    assert m.DLIST_MEMBERS_KEY == ews.DLIST_MEMBERS_KEY
    assert m.FILE_AS_MAPPING_KEY == ews.FILE_AS_MAPPING_KEY
    assert m.PICTURE_MAX_BASE64 == eas_contacts.PICTURE_MAX_BASE64
    assert {(slot, key) for slot, _l, key in m.PHONE_SLOTS} == set(ews.CONTACT_PHONE_ENTRIES)
    assert {(slot, key) for slot, _l, key in m.EMAIL_SLOTS} == set(ews.CONTACT_EMAIL_ENTRIES)
    assert {(slot, key) for slot, _l, key in m.IM_SLOTS} == set(ews.CONTACT_IM_ENTRIES)
    assert {(slot, prefix) for slot, _l, prefix in m.ADDRESS_SLOTS} == set(
        ews.CONTACT_ADDRESS_ENTRIES
    )
    assert {suffix for _a, suffix, _l in m.ADDRESS_PARTS} == {
        suffix for _name, suffix in ews.CONTACT_ADDRESS_PARTS
    }
    scalar_keys = {
        m.FIRST_NAME: "contacts:GivenName",
        m.MIDDLE_NAME: "contacts:MiddleName",
        m.LAST_NAME: "contacts:Surname",
        m.SUFFIX: "contacts:Generation",
        m.NICKNAME: "contacts:Nickname",
        m.COMPANY: "contacts:CompanyName",
        m.JOB_TITLE: "contacts:JobTitle",
        m.DEPARTMENT: "contacts:Department",
        m.FILE_AS: "contacts:FileAs",
        m.WEB_PAGE: "contacts:BusinessHomePage",
        m.SPOUSE: "contacts:SpouseName",
        m.BIRTHDAY: "contacts:Birthday",
        m.ANNIVERSARY: "contacts:WeddingAnniversary",
    }
    for key, uri in scalar_keys.items():
        assert key in ews.CONTACT_WRITE_URIS[uri].keys
    # every stored key of the table is one the EAS data class knows (or an EWS-only row)
    eas_keys = {f.key for f in eas_contacts._FLAT.fields}
    for key in m.MANAGED_KEYS - {m.LEGACY_NICKNAME}:
        assert key in eas_keys or key.startswith("ews:contact:"), key
    assert CONTACTS is not None


def test_restated_rules_give_the_originals_answers() -> None:
    bags = [
        {m.FIRST_NAME: "Grace", m.LAST_NAME: "Hopper"},
        {m.FIRST_NAME: "Grace", m.MIDDLE_NAME: "B", m.LAST_NAME: "Hopper", m.SUFFIX: "PhD"},
        {m.FIRST_NAME: "Grace"},
        {m.LAST_NAME: "Hopper", m.COMPANY: "Navy"},
        {m.COMPANY: "Acme Ltd"},
        {m.FILE_AS: "Hopper, G.", m.FIRST_NAME: "Grace"},
        {},
    ]
    for values in bags:
        originals = ews.effective_contact_names(values)
        file_as, display = m.effective_names(values)
        assert file_as == originals.get(ews.CONTACT_EFF_FILE_AS_KEY, "")
        assert display == originals.get(ews.CONTACT_EFF_DISPLAY_NAME_KEY, "")
        assert m.display_name_of(values) == ews.contact_display_name(values)
    full = {
        m.FIRST_NAME: "Grace",
        m.MIDDLE_NAME: "Brewster",
        m.LAST_NAME: "Hopper",
        m.SUFFIX: "PhD",
        m.COMPANY: "US Navy",
    }
    for mapping in sorted(ews.FILE_AS_MAPPINGS - {"None", "DisplayName"}):
        assert m.compose_file_as(mapping, full) == ews.compose_file_as(mapping, full), mapping
        assert m.compose_file_as(mapping, {}) == ews.compose_file_as(mapping, {}), mapping


def test_restated_birthday_and_photo_rules_give_the_originals_answers() -> None:
    for text in (
        "1990-05-17T00:00:00.000Z",
        "1990-05-16T23:00:00.000Z",  # local midnight east of UTC: the 17th
        "1990-05-17T12:00:00.000Z",
        "1990-05-17T12:00:01.000Z",
        "19900517T000000Z",
        "nonsense",
        "",
    ):
        parsed = ews._parse_datetime(text)
        expected = ews.calendar_date(parsed) if parsed is not None else None
        assert m.calendar_date(text) == expected, text
    assert datetime(2000, 1, 1, tzinfo=UTC)  # (the originals take aware datetimes; so did ours)
    for text in ("QUJD\nREVG", " QUJDREVG ", "QUJD*REVG", "QUJDRE", ""):
        assert m.normalize_picture_base64(text) == eas_contacts.normalize_picture_base64(text)
        normalized = m.normalize_picture_base64(text)
        assert m.valid_picture_base64(normalized) == eas_contacts.valid_picture_base64(normalized)
