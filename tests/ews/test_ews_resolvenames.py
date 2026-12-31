"""ResolveNames ([MS-OXWSRSLNM] 3.1.4.1) resolves to the right person at the right address.

A Resolution's Mailbox is what a mail client's auto-complete turns into a recipient. It used to
carry only a Name and an EmailAddress -- no RoutingType / MailboxType, which Exchange always
sends -- and a contact with three addresses always resolved to the first (typing the second
completed the first); the Name of "Jane Doe" was "Jane"; a personal distribution list could not
be reached at all; and SearchScope was read by nobody.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews import fieldmaps
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'resolve.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, "janet@corp.test", "pw", display_name="Janet Corporate")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _contact(
    factory: sessionmaker[Session],
    first: str,
    last: str,
    *emails: str,
    subject: str = "",
) -> None:
    props = [
        ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
        for key, value in (
            ("eas:Contacts:FirstName", first),
            ("eas:Contacts:LastName", last),
            ("eas:Contacts:Email1Address", emails[0] if len(emails) > 0 else ""),
            ("eas:Contacts:Email2Address", emails[1] if len(emails) > 1 else ""),
            ("eas:Contacts:Email3Address", emails[2] if len(emails) > 2 else ""),
        )
        if value
    ]
    _store(factory, "IPM.Contact", subject, props)


def _group(factory: sessionmaker[Session], name: str, *members: str) -> None:
    rows = [{"Name": address, "EmailAddress": address} for address in members]
    _store(
        factory,
        "IPM.DistList",
        name,
        [
            ItemProperty(
                prop_key=fieldmaps.DLIST_MEMBERS_KEY, prop_type=0x1F, value_text=json.dumps(rows)
            )
        ],
    )


def _store(
    factory: sessionmaker[Session], message_class: str, subject: str, props: Sequence[ItemProperty]
) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, SpecialFolder.CONTACTS)
        assert folder is not None
        create_item(
            session, folder=folder, message_class=message_class, subject=subject, properties=props
        )


async def _resolve(
    client: TestClient, entry: str, *, scope: str | None = None, full: bool = False, extra: str = ""
) -> Element:
    attrs = f' SearchScope="{scope}"' if scope else ""
    response = await EwsClient(client, username=ALICE, password="pw").call(
        f'<m:ResolveNames ReturnFullContactData="{"true" if full else "false"}"{attrs}>'
        f"{extra}<m:UnresolvedEntry>{entry}</m:UnresolvedEntry></m:ResolveNames>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('ResolveNamesResponseMessage')}")
    return message


def _boxes(message: Element) -> list[Element]:
    boxes = [r.find(_t("Mailbox")) for r in message.iter(_t("Resolution"))]
    return [box for box in boxes if box is not None]


def _addresses(message: Element) -> list[str]:
    return [box.findtext(_t("EmailAddress")) or "" for box in _boxes(message)]


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


# --------------------------------------------------------------------------- #
# The Mailbox
# --------------------------------------------------------------------------- #


async def test_a_directory_hit_says_it_is_an_smtp_mailbox(ews: Fixture) -> None:
    _factory, client = ews

    message = await _resolve(client, "alice")

    (box,) = _boxes(message)
    assert [child.tag.rsplit("}", 1)[-1] for child in box] == [
        "Name",
        "EmailAddress",
        "RoutingType",
        "MailboxType",
    ]
    assert box.findtext(_t("RoutingType")) == "SMTP"
    assert box.findtext(_t("MailboxType")) == "Mailbox"
    assert message.get("ResponseClass") == "Success"  # one resolution: no ambiguity


async def test_a_contact_hit_is_a_contact_with_the_item_to_follow_up(ews: Fixture) -> None:
    factory, client = ews
    _contact(factory, "Ann", "Lee", "ann@home.test")

    message = await _resolve(client, "ann@home")

    (box,) = _boxes(message)
    assert box.findtext(_t("MailboxType")) == "Contact"
    assert box.findtext(_t("RoutingType")) == "SMTP"
    item = box.find(_t("ItemId"))
    assert item is not None and item.get("Id") and item.get("ChangeKey")
    assert [c.tag.rsplit("}", 1)[-1] for c in box][-1] == "ItemId"  # EmailAddressType order


async def test_the_name_is_the_whole_name_and_a_whole_name_resolves(ews: Fixture) -> None:
    factory, client = ews
    _contact(factory, "Jane", "Doe", "jane@home.test")

    first_name = await _resolve(client, "doe")  # the surname alone
    full_name = await _resolve(client, "jane doe")  # not a substring of the FileAs "Doe, Jane"

    for message in (first_name, full_name):
        (box,) = _boxes(message)
        assert box.findtext(_t("Name")) == "Jane Doe"
        assert box.findtext(_t("EmailAddress")) == "jane@home.test"


async def test_a_whole_name_resolves_a_contact_with_a_file_as(ews: Fixture) -> None:
    """The first and the last name are two fields, and the File As a Mac writes, which is the
    DisplayName too, has a comma between them."""
    factory, client = ews
    names = {"FirstName": "Jane", "LastName": "Doe", "FileAs": "Doe, Jane"}
    emails = {"Email1Address": "jd@home.test", "Email2Address": "jane.doe@corp2.test"}
    props = [
        ItemProperty(prop_key=f"eas:Contacts:{key}", prop_type=0x1F, value_text=value)
        for key, value in {**names, **emails}.items()
    ]
    _store(factory, "IPM.Contact", "", props)

    for entry in ("jane doe", "Doe Jane", "doe, jane", "jane d"):
        assert _addresses(await _resolve(client, entry)) == ["jd@home.test"], entry
    # a word of the address says which one is meant
    assert _addresses(await _resolve(client, "jane corp2")) == ["jane.doe@corp2.test"]
    assert _code(await _resolve(client, "jane smith")) == "ErrorNameResolutionNoResults"
    # in the directory as well
    assert _addresses(await _resolve(client, "Corporate Janet")) == ["janet@corp.test"]


async def test_who_has_the_whole_name_is_the_only_one(ews: Fixture) -> None:
    """A program that asks for "ann lee" wants her address, and "ann" and "lee" are in Hannah Leeds
    as well. Word by word is for a name that nobody has as it was written."""
    factory, client = ews
    _contact(factory, "Hannah", "Leeds", "hannah@home.test")
    _contact(factory, "Lee Ann", "Smith", "leeann@home.test")
    _contact(factory, "Ann", "Lee", "ann@home.test")

    message = await _resolve(client, "ann lee")
    assert (_code(message), _addresses(message)) == ("NoError", ["ann@home.test"])
    assert _addresses(await _resolve(client, "smith lee")) == ["leeann@home.test"]
    assert _addresses(await _resolve(client, "smith le")) == ["leeann@home.test"]
    # (a word begins a word: "nah" is no name, but a part of one as ever)
    assert _code(await _resolve(client, "leeds nah")) == "ErrorNameResolutionNoResults"
    assert _addresses(await _resolve(client, "nah")) == ["hannah@home.test"]
    # the directory and the contacts are looked through together
    assert _addresses(await _resolve(client, "janet corp")) == ["janet@corp.test"]


# --------------------------------------------------------------------------- #
# A contact with several addresses
# --------------------------------------------------------------------------- #


async def test_the_address_that_was_typed_is_the_one_resolved(ews: Fixture) -> None:
    """Typing ``jane.work`` used to complete ``jane@home.example``, the first address."""
    factory, client = ews
    _contact(factory, "Jane", "Doe", "jane@home.test", "jane.work@corp2.test", "jane.third@x.test")

    second = await _resolve(client, "jane.work")
    third = await _resolve(client, "third@x")

    assert _addresses(second) == ["jane.work@corp2.test"]
    assert _addresses(third) == ["jane.third@x.test"]


async def test_a_name_resolves_the_contact_once_at_its_first_address(ews: Fixture) -> None:
    factory, client = ews
    _contact(factory, "Jane", "Doe", "jane@home.test", "jane.work@corp2.test")

    message = await _resolve(client, "doe")

    assert _addresses(message) == ["jane@home.test"]
    assert message.get("ResponseClass") == "Success"


async def test_every_address_that_matches_is_a_resolution(ews: Fixture) -> None:
    factory, client = ews
    _contact(factory, "Jane", "Doe", "jane@home.test", "jane@work.test")

    message = await _resolve(client, "jane@")

    assert _addresses(message) == ["jane@home.test", "jane@work.test"]
    assert message.get("ResponseClass") == "Warning"
    assert _code(message) == "ErrorNameResolutionMultipleResults"
    resolution_set = message.find(_m("ResolutionSet"))
    assert resolution_set is not None and resolution_set.get("TotalItemsInView") == "2"


async def test_a_contact_without_an_address_has_nothing_to_resolve_to(ews: Fixture) -> None:
    factory, client = ews
    _contact(factory, "Nomail", "Person")

    message = await _resolve(client, "nomail")

    assert message.get("ResponseClass") == "Warning"
    assert _code(message) == "ErrorNameResolutionNoResults"


# --------------------------------------------------------------------------- #
# Personal distribution lists
# --------------------------------------------------------------------------- #


async def test_a_personal_distribution_list_resolves_by_its_name_to_its_item(
    ews: Fixture,
) -> None:
    factory, client = ews
    _group(factory, "Rocket Crew", "bob@x.test", "amy@y.test")

    message = await _resolve(client, "rocket", full=True)

    (box,) = _boxes(message)
    assert box.findtext(_t("Name")) == "Rocket Crew"
    assert box.findtext(_t("MailboxType")) == "PrivateDL"
    assert box.find(_t("EmailAddress")) is None  # a list has no address of its own
    assert box.find(_t("RoutingType")) is None
    item = box.find(_t("ItemId"))
    assert item is not None
    assert message.find(f".//{_t('Contact')}") is None  # a list is not a contact

    # ... and the ItemId is what ExpandDL takes.
    (expanded,) = await EwsClient(client, username=ALICE, password="pw").expand_dl(
        item_id=item.get("Id")
    )
    assert expanded.get("ResponseClass") == "Success"
    members = [m.findtext(_t("EmailAddress")) for m in expanded.iter(_t("Mailbox"))]
    assert members == ["bob@x.test", "amy@y.test"]


# --------------------------------------------------------------------------- #
# SearchScope, ParentFolderIds
# --------------------------------------------------------------------------- #


async def test_the_default_scope_asks_the_directory_first(ews: Fixture) -> None:
    factory, client = ews
    _contact(factory, "Jan", "Contact", "jan@elsewhere.test")  # matches "jan"; so does Janet

    default = await _resolve(client, "jan")
    contacts_first = await _resolve(client, "jan", scope="ContactsActiveDirectory")

    assert _addresses(default) == ["janet@corp.test", "jan@elsewhere.test"]
    assert _addresses(contacts_first) == ["jan@elsewhere.test", "janet@corp.test"]
    assert [box.findtext(_t("MailboxType")) for box in _boxes(default)] == ["Mailbox", "Contact"]


async def test_scope_can_name_one_source(ews: Fixture) -> None:
    factory, client = ews
    _contact(factory, "Jan", "Contact", "jan@elsewhere.test")

    directory = await _resolve(client, "jan", scope="ActiveDirectory")
    contacts = await _resolve(client, "jan", scope="Contacts")

    assert _addresses(directory) == ["janet@corp.test"]
    assert _addresses(contacts) == ["jan@elsewhere.test"]
    assert directory.get("ResponseClass") == contacts.get("ResponseClass") == "Success"


async def test_parent_folder_ids_name_where_the_contacts_are(ews: Fixture) -> None:
    factory, client = ews
    _contact(factory, "Jan", "Contact", "jan@elsewhere.test")

    in_contacts = await _resolve(
        client,
        "jan",
        scope="Contacts",
        extra='<m:ParentFolderIds><t:DistinguishedFolderId Id="contacts"/></m:ParentFolderIds>',
    )
    in_inbox = await _resolve(
        client,
        "jan",
        scope="Contacts",
        extra='<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds>',
    )

    assert _addresses(in_contacts) == ["jan@elsewhere.test"]
    assert _code(in_inbox) == "ErrorNameResolutionNoResults"


# --------------------------------------------------------------------------- #
# The full contact data
# --------------------------------------------------------------------------- #


async def test_full_contact_data_names_where_the_contact_comes_from(ews: Fixture) -> None:
    factory, client = ews
    _contact(factory, "Ann", "Lee", "ann@home.test")

    from_directory = await _resolve(client, "alice", full=True)
    from_contacts = await _resolve(client, "ann@home", full=True)

    directory_contact = from_directory.find(f".//{_t('Contact')}")
    assert directory_contact is not None
    assert directory_contact.findtext(_t("ContactSource")) == "ActiveDirectory"  # [MS-OXWSRSLNM] 4
    names = [c.tag.rsplit("}", 1)[-1] for c in directory_contact]
    assert names.index("EmailAddresses") < names.index("ContactSource")
    contact = from_contacts.find(f".//{_t('Contact')}")
    assert contact is not None and contact.findtext(_t("GivenName")) == "Ann"
