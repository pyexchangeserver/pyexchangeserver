"""GetUserAvailability and the free/busy engine behind it.

* ``MergedOnly`` carries the merged string, an absent interval means 30, and what cannot be
  answered is an Error ``ResponseMessage`` carrying the code [MS-OXWAVLS] names, not a silent
  Success.
* One ``FreeBusyResponse`` per ``MailboxData``, in request order.

Every response is XSD-validated (against the [MS-OXWAVLS] schema) by the suite hook.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    ItemProperty,
    Mailbox,
    SpecialFolder,
    User,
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

WINDOW = ("2026-08-01T00:00:00Z", "2026-08-02T00:00:00Z")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        create_user(session, "bob@example.com", "pw")
        create_user(session, "carol@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _alice(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _seed(
    factory: sessionmaker[Session],
    owner: str,
    start: str,
    end: str,
    *,
    meeting_status: str | None = None,
    busy: str = "2",
) -> None:
    props = {
        "eas:Calendar:StartTime": start,
        "eas:Calendar:EndTime": end,
        "eas:Calendar:BusyStatus": busy,
    }
    if meeting_status is not None:
        props["eas:Calendar:MeetingStatus"] = meeting_status
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == owner)
        )
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Sync",
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in props.items()
            ],
        )


def _code(response: Element) -> str:
    message = response.find(_m("ResponseMessage"))
    assert message is not None
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _view(response: Element) -> Element:
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    return view


def _view_type(response: Element) -> str:
    return _view(response).findtext(_t("FreeBusyViewType")) or ""


# --------------------------------------------------------------------------- #
# The merged view, the default interval, the codes
# --------------------------------------------------------------------------- #


async def test_k41_merged_only_carries_the_merged_string_and_no_events(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "alice@example.com", "20260801T100000Z", "20260801T110000Z")
    (response,) = await _alice(client).get_user_availability(
        "alice@example.com", start=WINDOW[0], end=WINDOW[1], view="MergedOnly", interval=60
    )
    assert _code(response) == "NoError"
    assert _view_type(response) == "MergedOnly"
    assert _view(response).findtext(_t("MergedFreeBusy")) == "".join(
        "2" if i == 10 else "0" for i in range(24)
    )
    assert _view(response).find(_t("CalendarEventArray")) is None


async def test_k41_detailed_merged_carries_both(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "alice@example.com", "20260801T100000Z", "20260801T110000Z")
    (response,) = await _alice(client).get_user_availability(
        "alice@example.com", start=WINDOW[0], end=WINDOW[1], view="DetailedMerged", interval=60
    )
    assert _view(response).find(_t("MergedFreeBusy")) is not None
    assert _view(response).find(_t("CalendarEventArray")) is not None


async def test_k41_merged_only_with_no_interval_uses_thirty_minute_slots(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "alice@example.com", "20260801T100000Z", "20260801T110000Z")
    (response,) = await _alice(client).get_user_availability(
        "alice@example.com", start=WINDOW[0], end=WINDOW[1], view="MergedOnly"
    )
    merged = _view(response).findtext(_t("MergedFreeBusy")) or ""
    assert len(merged) == 48
    assert merged[20:22] == "22" and set(merged[:20] + merged[22:]) == {"0"}


async def test_k41_plain_free_busy_has_no_merged_string(ews: Fixture) -> None:
    _factory, client = ews
    (response,) = await _alice(client).get_user_availability(
        "alice@example.com", start=WINDOW[0], end=WINDOW[1], view="FreeBusy", interval=60
    )
    assert _view(response).find(_t("MergedFreeBusy")) is None
    assert _view(response).find(_t("CalendarEventArray")) is not None


async def test_k41_an_unknown_mailbox_is_error_mail_recipient_not_found(ews: Fixture) -> None:
    """[MS-OXWAVLS] §4.4.2: the example answer for a mailbox that is not in the directory."""
    _factory, client = ews
    (response,) = await _alice(client).get_user_availability(
        "nouser@example.com", start=WINDOW[0], end=WINDOW[1]
    )
    message = response.find(_m("ResponseMessage"))
    assert message is not None and message.get("ResponseClass") == "Error"
    assert _code(response) == "ErrorMailRecipientNotFound"
    assert message.findtext(_m("MessageText"))
    assert _view_type(response) == "None"


async def test_k41_a_calendar_that_withholds_free_busy_is_error_no_free_busy_access(
    ews: Fixture,
) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == "carol@example.com")
        )
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        set_folder_permission(session, calendar, "None")
    (response,) = await _alice(client).get_user_availability(
        "carol@example.com", start=WINDOW[0], end=WINDOW[1]
    )
    assert _code(response) == "ErrorNoFreeBusyAccess"
    assert _view_type(response) == "None"


@pytest.mark.parametrize("view", ["None", "Everything", "freebusy"])
async def test_k41_a_view_that_cannot_be_requested_is_error_invalid_free_busy_view_type(
    ews: Fixture, view: str
) -> None:
    _factory, client = ews
    (response,) = await _alice(client).get_user_availability(
        "alice@example.com", start=WINDOW[0], end=WINDOW[1], view=view
    )
    assert _code(response) == "ErrorInvalidFreeBusyViewType"
    assert _view_type(response) == "None"


# --------------------------------------------------------------------------- #
# One answer per MailboxData, in order
# --------------------------------------------------------------------------- #


async def test_k93_the_response_array_answers_the_request_array_one_for_one(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, "bob@example.com", "20260801T100000Z", "20260801T110000Z")
    transition = (
        "<t:Bias>0</t:Bias><t:Time>00:00:00</t:Time><t:DayOrder>1</t:DayOrder>"
        "<t:Month>1</t:Month><t:DayOfWeek>Sunday</t:DayOfWeek>"
    )
    body = (
        "<m:GetUserAvailabilityRequest>"
        f"<t:TimeZone><t:Bias>0</t:Bias><t:StandardTime>{transition}</t:StandardTime>"
        f"<t:DaylightTime>{transition}</t:DaylightTime></t:TimeZone>"
        "<m:MailboxDataArray>"
        "<t:MailboxData><t:Email><t:Address>bob@example.com</t:Address></t:Email>"
        "<t:AttendeeType>Required</t:AttendeeType></t:MailboxData>"
        "<t:MailboxData><t:Email><t:Name>no address</t:Name></t:Email>"
        "<t:AttendeeType>Required</t:AttendeeType></t:MailboxData>"
        "<t:MailboxData><t:Email><t:Address>ghost@example.com</t:Address></t:Email>"
        "<t:AttendeeType>Optional</t:AttendeeType></t:MailboxData>"
        "<t:MailboxData><t:Email><t:Address>alice@example.com</t:Address></t:Email>"
        "<t:AttendeeType>Organizer</t:AttendeeType></t:MailboxData>"
        "</m:MailboxDataArray>"
        "<t:FreeBusyViewOptions><t:TimeWindow>"
        f"<t:StartTime>{WINDOW[0]}</t:StartTime><t:EndTime>{WINDOW[1]}</t:EndTime>"
        "</t:TimeWindow><t:RequestedView>FreeBusy</t:RequestedView></t:FreeBusyViewOptions>"
        "</m:GetUserAvailabilityRequest>"
    )
    response = await _alice(client).call(body)
    answers = response.findall(f"{_m('FreeBusyResponseArray')}/{_m('FreeBusyResponse')}")
    assert [_code(a) for a in answers] == [
        "NoError",
        "ErrorMissingEmailAddress",
        "ErrorMailRecipientNotFound",
        "NoError",
    ]
    assert [_view_type(a) for a in answers] == ["FreeBusy", "None", "None", "FreeBusy"]


async def test_k93_an_error_answer_is_in_the_schema_order(ews: Fixture) -> None:
    """MessageText, ResponseCode, DescriptiveLinkKey: the wire order of an error message."""
    _factory, client = ews
    envelope = build_request_envelope(
        "<m:GetUserAvailabilityRequest>"
        "<t:TimeZone><t:Bias>0</t:Bias></t:TimeZone>"
        "<m:MailboxDataArray><t:MailboxData><t:Email><t:Address>ghost@example.com</t:Address>"
        "</t:Email><t:AttendeeType>Required</t:AttendeeType></t:MailboxData></m:MailboxDataArray>"
        "<t:FreeBusyViewOptions><t:TimeWindow>"
        f"<t:StartTime>{WINDOW[0]}</t:StartTime><t:EndTime>{WINDOW[1]}</t:EndTime>"
        "</t:TimeWindow></t:FreeBusyViewOptions></m:GetUserAvailabilityRequest>"
    )
    import base64

    token = base64.b64encode(b"alice@example.com:pw").decode()
    posted = await client.post(
        EWS_PATH,
        data=envelope.encode(),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    body = (await posted.read()).decode()
    assert posted.status == 200
    assert body.index("<m:MessageText>") < body.index("<m:ResponseCode>ErrorMailRecipientNotFound")
    assert body.index("<m:ResponseCode>") < body.index("<m:DescriptiveLinkKey>")
