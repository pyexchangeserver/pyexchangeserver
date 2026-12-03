"""ResolveRecipients ([MS-ASCMD] 2.2.1.15): resolve names, ambiguity, free/busy.

alice is the requester. bob and carol are the GAL (provisioned users); alice has two Contacts.
Availability comes from the shared free/busy engine, so bob's recurring meeting blocks every
occurrence in the window. Every response is XSD-validated by the suite hook.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.recurrence import WEEKLY, Recurrence
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    ItemProperty,
    Mailbox,
    SpecialFolder,
    User,
    UserAddress,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    set_folder_permission,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]
RR = "ResolveRecipients"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
        bob = create_user(
            session,
            "bob@example.com",
            "pw",
            display_name="Bob Builder",
            given_name="Bob",
            surname="Builder",
        )
        session.add(UserAddress(user_id=bob.id, address="robert@example.com"))
        create_user(session, "carol@example.com", "pw", display_name="Carol Builder")
        create_user(session, "dave@example.com", "pw", display_name="Dave Gone")
        dave = session.scalar(select(User).where(User.primary_address == "dave@example.com"))
        assert dave is not None
        dave.is_active = False
    _seed_contacts(factory)
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _mailbox_of(session: Session, address: str) -> Mailbox:
    mailbox = session.scalar(
        select(Mailbox)
        .join(User, Mailbox.owner_user_id == User.id)
        .where(User.primary_address == address)
    )
    assert mailbox is not None
    return mailbox


def _seed_contacts(factory: sessionmaker[Session]) -> None:
    contacts = {
        "Zed Outside": {
            "FirstName": "Zed",
            "LastName": "Outside",
            "Email1Address": "zed@other.example",
        },
        "Builder Supplies": {
            "FileAs": "Builder Supplies",
            "Email1Address": '"Supplies" <orders@supplies.example>',
        },
    }
    with session_scope(factory) as session:
        folder = folder_by_role(
            session, _mailbox_of(session, "alice@example.com").id, SpecialFolder.CONTACTS
        )
        assert folder is not None
        for subject, fields in contacts.items():
            create_item(
                session,
                folder=folder,
                message_class="IPM.Contact",
                subject=subject,
                date_received=datetime.now(UTC),
                properties=[
                    ItemProperty(prop_key=f"eas:Contacts:{tag}", prop_type=0x1F, value_text=value)
                    for tag, value in fields.items()
                ],
            )


def _seed_meeting(
    factory: sessionmaker[Session],
    owner: str,
    start: str,
    end: str,
    *,
    recurrence: Recurrence | None = None,
    busy: str = "2",
) -> None:
    props = {
        "eas:Calendar:StartTime": start,
        "eas:Calendar:EndTime": end,
        "eas:Calendar:BusyStatus": busy,
    }
    if recurrence is not None:
        props["eas:Calendar:_recurrence"] = recurrence.to_json()
    with session_scope(factory) as session:
        folder = folder_by_role(session, _mailbox_of(session, owner).id, SpecialFolder.CALENDAR)
        assert folder is not None
        create_item(
            session,
            folder=folder,
            message_class="IPM.Appointment",
            subject="Busy",
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in props.items()
            ],
        )


def _eas(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _request(
    to: Sequence[str],
    *,
    availability: tuple[str, str | None] | None = None,
    certificates: int | None = None,
    max_ambiguous: int | None = None,
    picture: bool = False,
    max_certificates: int | None = None,
) -> Element:
    root = Element(RR, "ResolveRecipients")
    for text in to:
        root.add(Element(RR, "To", text=text))
    options = Element(RR, "Options")
    if certificates is not None:
        options.add(Element(RR, "CertificateRetrieval", text=str(certificates)))
    if max_certificates is not None:
        options.add(Element(RR, "MaxCertificates", text=str(max_certificates)))
    if max_ambiguous is not None:
        options.add(Element(RR, "MaxAmbiguousRecipients", text=str(max_ambiguous)))
    if availability is not None:
        holder = options.add(Element(RR, "Availability"))
        holder.add(Element(RR, "StartTime", text=availability[0]))
        if availability[1] is not None:
            holder.add(Element(RR, "EndTime", text=availability[1]))
    if picture:
        picture_el = options.add(Element(RR, "Picture"))
        picture_el.add(Element(RR, "MaxSize", text="1024"))
        picture_el.add(Element(RR, "MaxPictures", text="10"))
    if options.children:
        root.add(options)
    return root


async def _resolve(client: TestClient, request: Element) -> Element:
    response = await _eas(client).send("ResolveRecipients", request)
    assert response is not None
    return response


def _text(node: Element, tag: str) -> str:
    child = node.find(tag)
    assert child is not None and child.text is not None, f"no <{tag}>"
    return child.text


def _responses(root: Element) -> list[Element]:
    return [child for child in root.children if child.tag == "Response"]


def _recipients(response: Element) -> list[Element]:
    return [child for child in response.children if child.tag == "Recipient"]


def _addresses(response: Element) -> list[str]:
    return [_text(r, "EmailAddress") for r in _recipients(response)]


# --- the command exists ------------------------------------------------------------------------ #


async def test_options_advertises_resolve_recipients(eas: Fixture) -> None:
    _factory, client = eas
    headers = await _eas(client).options()
    assert "ResolveRecipients" in headers["MS-ASProtocolCommands"].split(",")


# --- resolving ---------------------------------------------------------------------------------- #


async def test_exact_address_of_a_local_user_is_one_gal_entry(eas: Fixture) -> None:
    _factory, client = eas
    root = await _resolve(client, _request(["bob@example.com", "BOB@Example.com"]))
    assert _text(root, "Status") == "1"
    first, second = _responses(root)
    assert _text(first, "To") == "bob@example.com"
    assert _text(second, "To") == "BOB@Example.com"  # answered as it was asked
    for response in (first, second):
        assert _text(response, "Status") == "1"
        assert _text(response, "RecipientCount") == "1"
        (recipient,) = _recipients(response)
        assert _text(recipient, "Type") == "1"
        assert _text(recipient, "DisplayName") == "Bob Builder"
        assert _text(recipient, "EmailAddress") == "bob@example.com"
        assert recipient.find("Availability") is None  # not asked for


async def test_an_alias_resolves_to_the_users_primary_address(eas: Fixture) -> None:
    _factory, client = eas
    root = await _resolve(client, _request(["robert@example.com"]))
    (response,) = _responses(root)
    assert _text(response, "Status") == "1"
    assert _addresses(response) == ["bob@example.com"]


async def test_a_name_that_matches_one_person_resolves_to_them(eas: Fixture) -> None:
    _factory, client = eas
    root = await _resolve(client, _request(["alice", "Bob B"]))
    alice, bob = _responses(root)
    assert (_text(alice, "Status"), _addresses(alice)) == ("1", ["alice@example.com"])
    assert (_text(bob, "Status"), _addresses(bob)) == ("1", ["bob@example.com"])


async def test_a_contact_is_type_two_and_its_address_is_unwrapped(eas: Fixture) -> None:
    _factory, client = eas
    root = await _resolve(client, _request(["zed@other.example", "supplies"]))
    zed, supplies = _responses(root)
    (zed_recipient,) = _recipients(zed)
    assert _text(zed, "Status") == "1"
    assert _text(zed_recipient, "Type") == "2"
    assert _text(zed_recipient, "DisplayName") == "Zed Outside"
    assert _text(supplies, "Status") == "1"
    assert _addresses(supplies) == ["orders@supplies.example"]


async def test_unknown_names_and_addresses_are_unresolved(eas: Fixture) -> None:
    _factory, client = eas
    root = await _resolve(client, _request(["nobody@nowhere.example", "zzz", "", "dave"]))
    assert _text(root, "Status") == "1"
    for response in _responses(root):
        assert _text(response, "Status") == "4"
        assert response.find("Recipient") is None
    # An inactive user is not in the GAL.
    assert _responses(root)[3].find("RecipientCount") is None


async def test_several_matches_are_suggestions_and_the_limit_cuts_them_short(
    eas: Fixture,
) -> None:
    _factory, client = eas
    # "builder" is in Bob Builder, Carol Builder and the Builder Supplies contact.
    root = await _resolve(client, _request(["builder"]))
    (response,) = _responses(root)
    assert _text(response, "Status") == "2"
    assert _text(response, "RecipientCount") == "3"
    assert _addresses(response) == [
        "bob@example.com",
        "carol@example.com",
        "orders@supplies.example",
    ]
    assert [_text(r, "Type") for r in _recipients(response)] == ["1", "1", "2"]

    limited = await _resolve(client, _request(["builder"], max_ambiguous=2))
    (partial,) = _responses(limited)
    assert _text(partial, "Status") == "3"
    assert _text(partial, "RecipientCount") == "3"  # how many there are, not how many follow
    assert _addresses(partial) == ["bob@example.com", "carol@example.com"]

    none = await _resolve(client, _request(["builder"], max_ambiguous=0))
    (nothing,) = _responses(none)
    assert (_text(nothing, "Status"), len(_recipients(nothing))) == ("3", 0)


async def test_suggestions_carry_no_availability_certificates_or_picture(eas: Fixture) -> None:
    _factory, client = eas
    root = await _resolve(
        client,
        _request(
            ["builder"],
            availability=("2026-08-03T00:00:00.000Z", None),
            certificates=3,
            picture=True,
        ),
    )
    for recipient in _recipients(_responses(root)[0]):
        assert [child.tag for child in recipient.children] == [
            "Type",
            "DisplayName",
            "EmailAddress",
        ]


async def test_an_exact_name_beats_a_longer_one(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        create_user(session, "ann@example.com", "pw", display_name="Ann")
        create_user(session, "anna@example.com", "pw", display_name="Anna Karenina")
    root = await _resolve(client, _request(["Ann"]))
    (response,) = _responses(root)
    assert (_text(response, "Status"), _addresses(response)) == ("1", ["ann@example.com"])


# --- availability ------------------------------------------------------------------------------- #


async def test_availability_is_one_digit_per_half_hour(eas: Fixture) -> None:
    factory, client = eas
    # bob: busy 09:00-10:00, tentative 11:00-11:30, out of the office 12:00-12:30.
    _seed_meeting(factory, "bob@example.com", "20260803T090000Z", "20260803T100000Z")
    _seed_meeting(factory, "bob@example.com", "20260803T110000Z", "20260803T113000Z", busy="1")
    _seed_meeting(factory, "bob@example.com", "20260803T120000Z", "20260803T123000Z", busy="3")
    root = await _resolve(
        client,
        _request(
            ["bob@example.com"],
            availability=("2026-08-03T08:30:00.000Z", "2026-08-03T13:00:00.000Z"),
        ),
    )
    (response,) = _responses(root)
    (recipient,) = _recipients(response)
    availability = recipient.find("Availability")
    assert availability is not None
    assert _text(availability, "Status") == "1"
    #   8:30 9:00 9:30 10:00 10:30 11:00 11:30 12:00 12:30
    assert _text(availability, "MergedFreeBusy") == "022001030"
    assert [child.tag for child in availability.children] == ["Status", "MergedFreeBusy"]


async def test_availability_sees_every_occurrence_of_a_recurring_meeting(eas: Fixture) -> None:
    factory, client = eas
    _seed_meeting(
        factory,
        "bob@example.com",
        "20260706T090000Z",  # a Monday
        "20260706T100000Z",
        recurrence=Recurrence(type=WEEKLY, interval=1, day_of_week=2),
    )
    # Monday 13 .. Thursday 16 July: the 13th is a later occurrence than the master's own.
    root = await _resolve(
        client,
        _request(
            ["bob@example.com"],
            availability=("2026-07-13T08:00:00.000Z", "2026-07-16T08:00:00.000Z"),
        ),
    )
    (response,) = _responses(root)
    availability = _recipients(response)[0].find("Availability")
    assert availability is not None
    digits = _text(availability, "MergedFreeBusy")
    assert len(digits) == 3 * 48
    assert [i for i, d in enumerate(digits) if d != "0"] == [2, 3]  # 09:00 and 09:30 on the 13th


async def test_availability_defaults_to_seven_days(eas: Fixture) -> None:
    _factory, client = eas
    root = await _resolve(
        client, _request(["bob@example.com"], availability=("2026-08-03T00:00:00.000Z", None))
    )
    availability = _recipients(_responses(root)[0])[0].find("Availability")
    assert availability is not None
    assert len(_text(availability, "MergedFreeBusy")) == 7 * 48


async def test_availability_denied_by_the_calendars_permission_is_163(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        calendar = folder_by_role(
            session, _mailbox_of(session, "carol@example.com").id, SpecialFolder.CALENDAR
        )
        assert calendar is not None
        set_folder_permission(session, calendar, "None")
    root = await _resolve(
        client,
        _request(
            ["carol@example.com", "zed@other.example"],
            availability=("2026-08-03T00:00:00.000Z", "2026-08-04T00:00:00.000Z"),
        ),
    )
    for response in _responses(root):  # a withheld calendar, and a contact on another server
        availability = _recipients(response)[0].find("Availability")
        assert availability is not None
        assert _text(availability, "Status") == "163"
        assert availability.find("MergedFreeBusy") is None


async def test_availability_parameters_that_break_a_limit_are_protocol_errors(
    eas: Fixture,
) -> None:
    _factory, client = eas
    start = "2026-08-03T08:00:00.000Z"
    for availability in (
        ("garbage", None),  # StartTime invalid
        (start, "garbage"),  # EndTime invalid
        (start, "2026-08-03T08:20:00.000Z"),  # shorter than 30 minutes
        (start, "2026-08-03T07:00:00.000Z"),  # before the start
        (start, "2026-09-20T08:00:00.000Z"),  # more than 42 days
    ):
        root = await _resolve(client, _request(["bob@example.com"], availability=availability))
        assert _text(root, "Status") == "5", availability
        assert not _responses(root)
    # Exactly 30 minutes and exactly 42 days are inside the limits.
    for end in ("2026-08-03T08:30:00.000Z", "2026-09-14T08:00:00.000Z"):
        root = await _resolve(client, _request(["bob@example.com"], availability=(start, end)))
        assert _text(root, "Status") == "1", end


# --- certificates, pictures, limits ------------------------------------------------------------- #


async def test_certificate_and_picture_requests_answer_there_are_none(eas: Fixture) -> None:
    _factory, client = eas
    root = await _resolve(
        client,
        _request(["bob@example.com"], certificates=2, max_certificates=5, picture=True),
    )
    (recipient,) = _recipients(_responses(root)[0])
    assert [child.tag for child in recipient.children] == [
        "Type",
        "DisplayName",
        "EmailAddress",
        "Certificates",
        "Picture",
    ]
    certificates = recipient.find("Certificates")
    picture = recipient.find("Picture")
    assert certificates is not None and picture is not None
    assert _text(certificates, "Status") == "7"
    assert _text(picture, "Status") == "173"
    # The default is not to retrieve certificates (CertificateRetrieval 1).
    plain = await _resolve(client, _request(["bob@example.com"], certificates=1))
    (plain_recipient,) = _recipients(_responses(plain)[0])
    assert plain_recipient.find("Certificates") is None


async def test_request_limits(eas: Fixture) -> None:
    _factory, client = eas
    many = await _resolve(client, _request(["x"] * 101))
    assert _text(many, "Status") == "5" and not _responses(many)
    hundred = await _resolve(client, _request(["x"] * 100))
    assert (_text(hundred, "Status"), len(_responses(hundred))) == ("1", 100)
    long_ok = await _resolve(client, _request(["a" * 256]))
    assert _text(long_ok, "Status") == "1"
    assert _text(_responses(long_ok)[0], "Status") == "4"
    too_long = await _resolve(client, _request(["a" * 257]))
    assert _text(too_long, "Status") == "5"
    none = await _resolve(client, _request([]))
    assert _text(none, "Status") == "5"
    for bad in (
        _request(["bob"], max_ambiguous=10000),
        _request(["bob"], max_certificates=10000),
        _request(["bob"], certificates=4),
    ):
        assert _text(await _resolve(client, bad), "Status") == "5"


# --- a cancelled meeting blocks nothing ---------------------------------------------- #


async def test_availability_ignores_a_cancelled_meeting(eas: Fixture) -> None:
    """One engine for EWS GetUserAvailability and this command: bob's cancelled meeting (his copy
    of a received cancellation, MeetingStatus 7) stays on his calendar but reads free."""
    factory, client = eas
    _seed_meeting(factory, "bob@example.com", "20260803T090000Z", "20260803T100000Z")
    _seed_meeting(factory, "bob@example.com", "20260803T110000Z", "20260803T113000Z")
    with session_scope(factory) as session:
        calendar = folder_by_role(
            session, _mailbox_of(session, "bob@example.com").id, SpecialFolder.CALENDAR
        )
        assert calendar is not None
        cancelled = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Canceled: Sync",
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in {
                    "eas:Calendar:StartTime": "20260803T120000Z",
                    "eas:Calendar:EndTime": "20260803T123000Z",
                    "eas:Calendar:BusyStatus": "2",
                    "eas:Calendar:MeetingStatus": "7",
                }.items()
            ],
        )
        assert cancelled.id
    root = await _resolve(
        client,
        _request(
            ["bob@example.com"],
            availability=("2026-08-03T08:30:00.000Z", "2026-08-03T13:00:00.000Z"),
        ),
    )
    (response,) = _responses(root)
    availability = _recipients(response)[0].find("Availability")
    assert availability is not None
    #   8:30 9:00 9:30 10:00 10:30 11:00 11:30 12:00 12:30 -- the 12:00 meeting is cancelled
    assert _text(availability, "MergedFreeBusy") == "022002000"
