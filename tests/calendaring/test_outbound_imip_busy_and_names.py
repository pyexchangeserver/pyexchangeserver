"""Outbound iMIP polish: the intended busy status, and names in the To header.

[MS-OXCICAL] 2.1.3.1.1.20.34: "If the METHOD property is REQUEST, PidLidIntendedBusyStatus SHOULD be
exported as X-MICROSOFT-CDO-INTENDEDSTATUS using the same export mapping as X-MICROSOFT-CDO-
BUSYSTATUS" -- the organizer's own busy status at the time the request was sent ([MS-OXOCAL]
2.2.6.4). A Meeting Cancellation's is olFree ([MS-OXOCAL] 3.1.4.9.1, 2.2.8.3). 2.1.3.1.1.20.23: the
STATUS property "SHOULD NOT be exported" (so a REQUEST carries no STATUS:CONFIRMED; the CANCEL's
STATUS:CANCELLED is RFC 5546 3.2.5's, which Google and Outlook.com read). The To line names each
guest the way the ATTENDEE line's CN does (RFC 5322 quoting, RFC 2047 for a non-ASCII name).
"""

from __future__ import annotations

from email import message_from_bytes
from email.policy import default as default_policy
from typing import Any

import pytest
from sqlalchemy import select

from meeting_fidelity_support import (
    ATT,
    ORG,
    Fixture,
    cal_xml,
    create,
    duo,  # noqa: F401  (the fixture)
    ews_as,
    new_uid,
)
from pyexchangeserver.content.imip import (
    OccurrenceOverride,
    Party,
    build_meeting_email,
    build_vcalendar,
    parse_vcalendar,
)
from pyexchangeserver.store import Item, session_scope

ORGANIZER = Party(email="olivia@example.com", name="Olivia Organizer")
GUEST = Party(email="gus@example.org", name="Gus Guest")
FIELDS: dict[str, Any] = {
    "uid": "u1",
    "dtstamp": "20261101T080000Z",
    "dtstart": "20261102T100000Z",
    "dtend": "20261102T110000Z",
    "summary": "Planning",
    "organizer": ORGANIZER,
    "attendees": [GUEST],
}


def _vcal(**overrides: Any) -> str:
    return build_vcalendar(**{**FIELDS, **overrides})


def _lines(vcalendar: str) -> list[str]:
    return vcalendar.replace("\r\n ", "").split("\r\n")


@pytest.mark.parametrize(
    ("busy", "name", "transp"),
    [
        (0, "FREE", "TRANSPARENT"),
        (1, "TENTATIVE", "OPAQUE"),
        (2, "BUSY", "OPAQUE"),
        (3, "OOF", "OPAQUE"),
        (4, "WORKINGELSEWHERE", "TRANSPARENT"),
    ],
)
def test_f5_a_request_carries_the_intended_status_and_a_matching_transp(
    busy: int, name: str, transp: str
) -> None:
    lines = _lines(_vcal(busy_status=busy))

    assert f"X-MICROSOFT-CDO-INTENDEDSTATUS:{name}" in lines
    assert f"X-MICROSOFT-CDO-BUSYSTATUS:{name}" in lines
    assert f"TRANSP:{transp}" in lines


@pytest.mark.parametrize("busy", [0, 1, 2, 3, 4])
def test_f5_what_we_send_is_what_we_read_back_as_intended(busy: int) -> None:
    vcalendar = _vcal(busy_status=busy)

    assert parse_vcalendar(vcalendar)["intendedbusy"] == str(busy)


def test_f5_an_edited_occurrence_states_its_own_intended_status() -> None:
    override = OccurrenceOverride(
        recurrence_id="20261103T100000Z",
        dtstart="20261103T100000Z",
        dtend="20261103T110000Z",
        summary="Planning",
        busy_status=0,
    )
    lines = _lines(_vcal(rrule="FREQ=DAILY;COUNT=3", busy_status=2, overrides=[override]))

    intended = [line for line in lines if line.startswith("X-MICROSOFT-CDO-INTENDEDSTATUS:")]
    assert intended == [
        "X-MICROSOFT-CDO-INTENDEDSTATUS:BUSY",
        "X-MICROSOFT-CDO-INTENDEDSTATUS:FREE",
    ]


def test_f5_a_cancellation_is_free_and_says_cancelled() -> None:
    lines = _lines(_vcal(method="CANCEL", busy_status=2, sequence=1))

    assert "STATUS:CANCELLED" in lines  # (RFC 5546 3.2.5)
    assert "X-MICROSOFT-CDO-BUSYSTATUS:FREE" in lines  # ([MS-OXOCAL] 3.1.4.9.1: olFree)
    assert "TRANSP:TRANSPARENT" in lines
    assert not any(line.startswith("X-MICROSOFT-CDO-INTENDEDSTATUS") for line in lines)


@pytest.mark.parametrize("method", ["REPLY", "COUNTER"])
def test_f5_an_answer_states_no_intended_status(method: str) -> None:
    answering = [Party(email=GUEST.email, partstat="ACCEPTED")]

    lines = _lines(_vcal(attendees=answering, method=method))

    assert not any(line.startswith("X-MICROSOFT-CDO-INTENDEDSTATUS") for line in lines)


def test_f5_no_status_confirmed_is_exported_on_a_request() -> None:
    """[MS-OXCICAL] 2.1.3.1.1.20.23: STATUS "SHOULD NOT be exported"."""
    lines = _lines(_vcal())

    assert not any(line.startswith("STATUS:") for line in lines)


# --------------------------------------------------------------------------- #
# The To line
# --------------------------------------------------------------------------- #


def _to(message: bytes) -> list[tuple[str, str]]:
    parsed = message_from_bytes(message, policy=default_policy)
    header = parsed["To"]
    return [(a.display_name, a.addr_spec) for a in header.addresses]


def _mail(attendees: list[Party], organizer: Party = ORGANIZER) -> bytes:
    return build_meeting_email(
        organizer=organizer,
        attendees=attendees,
        subject="Planning",
        vcalendar=_vcal(attendees=attendees),
    )


def test_f5_the_to_line_names_every_guest() -> None:
    mail = _mail([GUEST, Party(email="hal@example.org", name="Hal")])

    assert _to(mail) == [("Gus Guest", "gus@example.org"), ("Hal", "hal@example.org")]


def test_f5_a_name_with_a_comma_stays_one_mailbox() -> None:
    mail = _mail([Party(email="doe@example.org", name="Doe, John")])

    assert _to(mail) == [("Doe, John", "doe@example.org")]
    assert b'To: "Doe, John" <doe@example.org>' in mail


def test_f5_a_non_ascii_name_is_encoded_and_decodes_back() -> None:
    mail = _mail([Party(email="anna@example.org", name="Ánna Ünal 李雷")])

    header = mail.split(b"\n\n", 1)[0]
    assert b"=?utf-8?" in header  # RFC 2047: the header itself is ASCII
    header.decode("ascii")
    assert _to(mail) == [("Ánna Ünal 李雷", "anna@example.org")]


def test_f5_a_party_with_no_name_or_only_its_address_is_the_bare_address() -> None:
    mail = _mail([Party(email="a@example.org"), Party(email="b@example.org", name="b@example.org")])

    assert _to(mail) == [("", "a@example.org"), ("", "b@example.org")]
    assert b"To: a@example.org, b@example.org" in mail


def test_f5_a_name_cannot_start_a_header_of_its_own() -> None:
    mail = _mail([Party(email="eve@example.org", name="Eve\r\nBcc: spy@example.org")])

    parsed = message_from_bytes(mail, policy=default_policy)
    assert parsed["Bcc"] is None
    assert [a for _name, a in _to(mail)] == ["eve@example.org"]


def test_f5_a_reply_names_the_organizer() -> None:
    reply = build_meeting_email(
        organizer=Party(email=GUEST.email, name=GUEST.name, partstat="ACCEPTED"),
        attendees=[ORGANIZER],
        subject="Accepted: Planning",
        vcalendar=_vcal(method="REPLY"),
        method="REPLY",
    )

    assert _to(reply) == [("Olivia Organizer", "olivia@example.com")]


async def test_f5_a_meeting_made_on_the_mac_reaches_the_guest_with_names(
    duo: Fixture,  # noqa: F811
) -> None:
    """End to end: the invitation the server files for a local guest names the guest and the
    organizer in its headers (the guest's name as the Mac typed it)."""
    factory, client = duo
    org = ews_as(client, ORG)
    item = cal_xml(uid=new_uid(), required=[ATT]).replace(
        f"<t:Mailbox><t:EmailAddress>{ATT}</t:EmailAddress></t:Mailbox>",
        f"<t:Mailbox><t:Name>Attendee, Andy</t:Name><t:EmailAddress>{ATT}</t:EmailAddress>"
        "</t:Mailbox>",
    )
    await create(org, item)

    with session_scope(factory) as session:
        stored = session.scalars(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        ).one()
        assert stored.mime_blob is not None
        raw = bytes(stored.mime_blob)
    parsed = message_from_bytes(raw, policy=default_policy)
    assert parsed["From"].addresses[0].display_name == "Olivia Organizer"
    assert [(a.display_name, a.addr_spec) for a in parsed["To"].addresses] == [
        ("Attendee, Andy", ATT)
    ]
