"""Bundle R1 -- request-gated breadth: HTML options, MimeContent, attachments, BodyPart.

Every behaviour here switches on ONLY when the request asks for it, so the Apple clients (macOS
Mail over EWS, iOS over EAS 16.1) see the bytes they always did; the replay corpora
(``tests/device/replay``) prove that, and the tests below pin the gated behaviour plus the "nothing
asked, nothing changed" half of each key.
"""

from __future__ import annotations

import base64
import re
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.policy import default
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.htmlbody import transform_html
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

OWNER = "alice@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'r1.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EwsClient:
    return EwsClient(client, username=OWNER, password="pw")


def _q(name: str) -> str:
    return f"{{{NS_T}}}{name}"


def _item_id(message: Element) -> str:
    node = message.find(f".//{_q('ItemId')}")
    assert node is not None
    return node.attrib["Id"]


#: The body the Microsoft suite creates (TestSuiteBase.cs:917): a link with a target, no meta tag.
ITS_HTML = (
    '<html><head><title>Test</title></head><body><script type="text/javascript">'
    "It's in script block.</script>It's out of script block."
    '<a href = " http://www.microsoft.com" target="_top"><img src="http://example.com/x.png" />'
    "</a></body></html>"
)


async def _create_html_message(client: TestClient, html: str = ITS_HTML) -> str:
    body = (
        '<m:CreateItem MessageDisposition="SaveOnly"><m:Items><t:Message>'
        "<t:Subject>r1 html</t:Subject>"
        f'<t:Body BodyType="HTML">{escape(html)}</t:Body>'
        "</t:Message></m:Items></m:CreateItem>"
    )
    response = await _client(client).call(body)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    return _item_id(message)


async def _get(client: TestClient, item_id: str, shape_xml: str) -> Element:
    body = (
        f"<m:GetItem><m:ItemShape>{shape_xml}</m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    response = await _client(client).call(body)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetItemResponseMessage")
    return message


def _body_text(message: Element) -> str:
    node = message.find(f".//{_q('Body')}")
    assert node is not None and node.text is not None
    return node.text


def _its_charset(html: str) -> str:
    """TestSuiteHelper.GetCharsetOfHTML, verbatim."""
    match = re.search(r'<meta([^<]*)charset=([^<]*)"', html, re.IGNORECASE | re.MULTILINE)
    return match.group(2).lower() if match else ""


def _its_target(html: str) -> str:
    """TestSuiteHelper.GetTargetAttribute, verbatim."""
    match = re.search(r'<a([^<]*)target=([^<]*)"', html, re.IGNORECASE | re.MULTILINE)
    return match.group(2).lower() if match else ""


# --------------------------------------------------------------------------- #
# r1-01  ConvertHtmlCodePageToUTF8
# --------------------------------------------------------------------------- #


async def test_convert_html_code_page_true_declares_utf8(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create_html_message(client)
    shape = (
        "<t:BaseShape>AllProperties</t:BaseShape>"
        "<t:ConvertHtmlCodePageToUTF8>true</t:ConvertHtmlCodePageToUTF8>"
    )
    html = _body_text(await _get(client, item_id, shape))
    assert _its_charset(html) == "utf-8"
    # Only the declaration was added: the document is otherwise as stored.
    declaration = '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
    assert html.replace(declaration, "").rstrip("\n") == ITS_HTML


async def test_convert_html_code_page_unspecified_converts_on_a_full_shape(ews: Fixture) -> None:
    """R21498: "MUST be set to true or the element MUST NOT be specified" to convert."""
    _factory, client = ews
    item_id = await _create_html_message(client)
    html = _body_text(await _get(client, item_id, "<t:BaseShape>AllProperties</t:BaseShape>"))
    assert _its_charset(html) == "utf-8"


async def test_convert_html_code_page_false_leaves_the_body_alone(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create_html_message(client)
    shape = (
        "<t:BaseShape>AllProperties</t:BaseShape>"
        "<t:ConvertHtmlCodePageToUTF8>false</t:ConvertHtmlCodePageToUTF8>"
    )
    html = _body_text(await _get(client, item_id, shape))
    assert _its_charset(html) != "utf-8"
    assert html.rstrip("\n") == ITS_HTML


async def test_idonly_shape_without_the_element_is_not_converted(ews: Fixture) -> None:
    """The Apple shape (IdOnly + item:Body) reads the body exactly as stored."""
    _factory, client = ews
    item_id = await _create_html_message(client)
    shape = (
        "<t:BaseShape>IdOnly</t:BaseShape>"
        '<t:AdditionalProperties><t:FieldURI FieldURI="item:Body"/></t:AdditionalProperties>'
    )
    assert _body_text(await _get(client, item_id, shape)).rstrip("\n") == ITS_HTML


def test_convert_rewrites_a_declared_code_page_in_place() -> None:
    src = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; '
        'charset=windows-1252"></head><p>café</p></html>'
    )
    out = transform_html(src, convert_to_utf8=True)
    assert out == src.replace("windows-1252", "utf-8")
    html5 = '<meta charset="ISO-8859-1"><p>x'
    assert transform_html(html5, convert_to_utf8=True) == '<meta charset="utf-8"><p>x'


def test_convert_leaves_markup_in_scripts_and_comments_alone() -> None:
    src = (
        '<head><script>var m = "<meta charset=latin1>";</script>'
        "<!-- <meta charset=latin1> --></head>"
    )
    out = transform_html(src, convert_to_utf8=True)
    assert "<meta charset=latin1>" in out
    assert out.count("charset=utf-8") == 1


def test_transform_is_the_identity_when_nothing_is_asked() -> None:
    assert transform_html(ITS_HTML) is ITS_HTML or transform_html(ITS_HTML) == ITS_HTML


# --------------------------------------------------------------------------- #
# r1-02  AddBlankTargetToLinks
# --------------------------------------------------------------------------- #


async def test_add_blank_target_true_sets_every_link_blank(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create_html_message(client)
    shape = (
        "<t:BaseShape>AllProperties</t:BaseShape>"
        "<t:AddBlankTargetToLinks>true</t:AddBlankTargetToLinks>"
    )
    html = _body_text(await _get(client, item_id, shape))
    assert "blank" in _its_target(html)
    assert 'target="_top"' not in html
    assert html.count("target=") == 1  # replaced, not duplicated


async def test_add_blank_target_false_or_absent_keeps_the_stored_target(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create_html_message(client)
    for extra in ("<t:AddBlankTargetToLinks>false</t:AddBlankTargetToLinks>", ""):
        shape = f"<t:BaseShape>AllProperties</t:BaseShape>{extra}"
        html = _body_text(await _get(client, item_id, shape))
        assert "blank" not in _its_target(html)
        assert 'target="_top"' in html


async def test_add_blank_target_on_idonly_shape_is_honoured_and_only_that(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create_html_message(client)
    shape = (
        "<t:BaseShape>IdOnly</t:BaseShape>"
        "<t:AddBlankTargetToLinks>true</t:AddBlankTargetToLinks>"
        '<t:AdditionalProperties><t:FieldURI FieldURI="item:Body"/></t:AdditionalProperties>'
    )
    html = _body_text(await _get(client, item_id, shape))
    # The code page is NOT converted (IdOnly + element left out is the untouched Apple shape).
    assert _its_charset(html) == ""
    assert html.rstrip("\n") == ITS_HTML.replace('target="_top"', 'target="_blank"')


def test_add_blank_target_adds_the_attribute_where_there_is_none() -> None:
    src = '<p><a href="x">1</a><A HREF=y TARGET=_self>2</A><a href=z target>3</a><abbr>no</abbr>'
    out = transform_html(src, blank_targets=True)
    assert out == (
        '<p><a href="x" target="_blank">1</a><A HREF=y TARGET="_blank">2</A>'
        '<a href=z target="_blank">3</a><abbr>no</abbr>'
    )


def test_add_blank_target_ignores_links_in_scripts_and_comments() -> None:
    src = '<script>x = "<a href=1>";</script><!-- <a href=2> --><a href=3>t</a>'
    out = transform_html(src, blank_targets=True)
    assert out == (
        '<script>x = "<a href=1>";</script><!-- <a href=2> --><a href=3 target="_blank">t</a>'
    )


async def test_html_options_reach_the_other_item_types(ews: Fixture) -> None:
    """The Microsoft suite repeats the check on a contact, a task and a calendar item."""
    _factory, client = ews
    ews_client = _client(client)
    created: list[tuple[str, str]] = []
    for element, fields in (
        ("Contact", "<t:GivenName>Rhea</t:GivenName>"),
        ("Task", "<t:Subject>t</t:Subject>"),
        (
            "CalendarItem",
            "<t:Subject>c</t:Subject><t:Start>2030-01-01T10:00:00Z</t:Start>"
            "<t:End>2030-01-01T11:00:00Z</t:End>",
        ),
    ):
        body = f'<t:Body BodyType="HTML">{escape(ITS_HTML)}</t:Body>'
        if element == "Contact":
            fields = body + fields
        elif element == "Task":
            fields = fields[: -len("</t:Subject>")] + "</t:Subject>" + body
        else:
            fields = fields.replace("<t:Start>", body + "<t:Start>")
        (message,) = await ews_client.create_pim_item(element, fields)
        created.append((element, _item_id(message)))
    for element, item_id in created:
        shape = (
            "<t:BaseShape>AllProperties</t:BaseShape>"
            "<t:ConvertHtmlCodePageToUTF8>true</t:ConvertHtmlCodePageToUTF8>"
            "<t:AddBlankTargetToLinks>true</t:AddBlankTargetToLinks>"
        )
        html = _body_text(await _get(client, item_id, shape))
        assert _its_charset(html) == "utf-8", element
        assert "blank" in _its_target(html), element


# --------------------------------------------------------------------------- #
# r1-03  IncludeMimeContent for contacts, lists, appointments, tasks and posts
# --------------------------------------------------------------------------- #

#: The base64 check of the Microsoft suite (TestSuiteHelper.IsBase64String).
_BASE64 = re.compile(
    r"^([A-Za-z0-9+/]{4})*([A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)$"
)

_PIM_ITEMS = {
    "Contact": (
        "<t:Subject>vcard</t:Subject><t:GivenName>Rhea</t:GivenName><t:Surname>Stone</t:Surname>"
        "<t:CompanyName>Acme, Inc</t:CompanyName>"
        '<t:EmailAddresses><t:Entry Key="EmailAddress1">rhea@example.net</t:Entry>'
        "</t:EmailAddresses>"
        '<t:PhoneNumbers><t:Entry Key="MobilePhone">+44 7700 900123</t:Entry></t:PhoneNumbers>'
    ),
    "DistributionList": (
        "<t:Subject>team</t:Subject><t:Members><t:Member><t:Mailbox><t:Name>Bo</t:Name>"
        "<t:EmailAddress>bo@example.net</t:EmailAddress></t:Mailbox></t:Member></t:Members>"
    ),
    "CalendarItem": (
        "<t:Subject>standup</t:Subject><t:Start>2030-03-04T09:00:00Z</t:Start>"
        "<t:End>2030-03-04T09:30:00Z</t:End><t:Location>Room 1</t:Location>"
    ),
    "Task": '<t:Subject>file taxes</t:Subject><t:Body BodyType="Text">by April</t:Body>',
    "PostItem": "<t:Subject>notice board</t:Subject>",
}


async def _create_pim(client: TestClient, element: str) -> str:
    (message,) = await _client(client).create_pim_item(element, _PIM_ITEMS[element])
    assert message.findtext(f"{{{NS_M}}}ResponseCode") == "NoError", element
    return _item_id(message)


def _mime_of(message: Element) -> tuple[bytes, str]:
    node = message.find(f".//{_q('MimeContent')}")
    assert node is not None and node.text is not None
    assert _BASE64.match(node.text)
    return base64.b64decode(node.text), node.attrib["CharacterSet"]


async def test_include_mime_content_for_every_pim_item_type(ews: Fixture) -> None:
    _factory, client = ews
    for element, marker in (
        ("Contact", "BEGIN:VCARD"),
        ("DistributionList", "BEGIN:VCARD"),
        ("CalendarItem", "BEGIN:VCALENDAR"),
        ("Task", "BEGIN:VTODO"),
        ("PostItem", ""),
    ):
        item_id = await _create_pim(client, element)
        shape = (
            "<t:BaseShape>AllProperties</t:BaseShape>"
            "<t:IncludeMimeContent>true</t:IncludeMimeContent>"
        )
        raw, charset = _mime_of(await _get(client, item_id, shape))
        assert charset
        parsed = message_from_bytes(raw, policy=default)
        assert parsed["Subject"], element
        assert marker in raw.decode("utf-8"), element
        # Asked again: the same stream; not asked: no MimeContent.
        again, _ = _mime_of(await _get(client, item_id, shape))
        assert again == raw, element
        plain = await _get(
            client,
            item_id,
            "<t:BaseShape>AllProperties</t:BaseShape><t:IncludeMimeContent>false</t:IncludeMimeContent>",
        )
        assert plain.find(f".//{_q('MimeContent')}") is None, element


async def test_contact_vcard_carries_the_contact(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create_pim(client, "Contact")
    shape = "<t:BaseShape>IdOnly</t:BaseShape><t:IncludeMimeContent>true</t:IncludeMimeContent>"
    raw, _ = _mime_of(await _get(client, item_id, shape))
    text = raw.decode("utf-8")
    assert "FN:Rhea Stone" in text
    assert "N:Stone;Rhea;;;" in text
    assert "ORG:Acme\\, Inc" in text
    assert "EMAIL;TYPE=INTERNET:rhea@example.net" in text
    assert "TEL;TYPE=CELL:+44 7700 900123" in text


async def test_list_vcard_names_its_members_and_task_vtodo_its_state(ews: Fixture) -> None:
    _factory, client = ews
    shape = "<t:BaseShape>IdOnly</t:BaseShape><t:IncludeMimeContent>true</t:IncludeMimeContent>"
    raw, _ = _mime_of(await _get(client, await _create_pim(client, "DistributionList"), shape))
    text = raw.decode("utf-8")
    assert "KIND:group" in text and "MEMBER:mailto:bo@example.net" in text
    raw, _ = _mime_of(await _get(client, await _create_pim(client, "Task"), shape))
    text = raw.decode("utf-8")
    assert "SUMMARY:file taxes" in text and "STATUS:NEEDS-ACTION" in text


async def test_calendar_item_mime_is_an_icalendar_event(ews: Fixture) -> None:
    _factory, client = ews
    shape = "<t:BaseShape>IdOnly</t:BaseShape><t:IncludeMimeContent>true</t:IncludeMimeContent>"
    raw, _ = _mime_of(await _get(client, await _create_pim(client, "CalendarItem"), shape))
    text = raw.decode("utf-8").replace("\r\n", "\n")
    assert "METHOD:PUBLISH" in text
    assert "DTSTART:20300304T090000Z" in text and "SUMMARY:standup" in text
    assert "LOCATION:Room 1" in text


async def test_idonly_without_include_mime_adds_no_mime_to_pim_items(ews: Fixture) -> None:
    """What the Apple clients send (IncludeMimeContent false / absent) is unchanged."""
    _factory, client = ews
    item_id = await _create_pim(client, "Contact")
    for shape in ("<t:BaseShape>IdOnly</t:BaseShape>", "<t:BaseShape>AllProperties</t:BaseShape>"):
        assert (await _get(client, item_id, shape)).find(f".//{_q('MimeContent')}") is None


# --------------------------------------------------------------------------- #
# r1-04  CreateAttachment of an ItemAttachment: the two refusals the spec names
# --------------------------------------------------------------------------- #


async def _create_item_attachment(client: TestClient, parent: str, inner: str) -> Element:
    body = (
        f'<m:CreateAttachment><m:ParentItemId Id="{parent}"/><m:Attachments>'
        f"<t:ItemAttachment><t:Name>child</t:Name>{inner}</t:ItemAttachment>"
        "</m:Attachments></m:CreateAttachment>"
    )
    response = await _client(client).call(body)
    (message,) = response.findall(
        f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateAttachmentResponseMessage"
    )
    return message


async def test_a_meeting_message_cannot_be_an_item_attachment(ews: Fixture) -> None:
    """MS-OXWSATT R318001 (S01_TC10): all four meeting message kinds."""
    _factory, client = ews
    parent = await _create_html_message(client)
    for tag in ("MeetingMessage", "MeetingRequest", "MeetingResponse", "MeetingCancellation"):
        message = await _create_item_attachment(client, parent, f"<t:{tag}/>")
        assert message.get("ResponseClass") == "Error", tag
        code = message.findtext(f"{{{NS_M}}}ResponseCode")
        assert code == "ErrorInvalidItemForOperationCreateItemAttachment", tag
        assert message.find(f"{{{NS_M}}}Attachments") is not None  # schema-valid even on error


async def test_an_item_attachment_with_no_item_is_missing_its_item(ews: Fixture) -> None:
    """MS-OXWSATT R78002 (S01_TC12): none of the ItemAttachmentType's item children."""
    _factory, client = ews
    parent = await _create_html_message(client)
    message = await _create_item_attachment(client, parent, "")
    assert message.get("ResponseClass") == "Error"
    assert message.findtext(f"{{{NS_M}}}ResponseCode") == "ErrorMissingItemForCreateItemAttachment"


async def test_another_embedded_item_stays_unsupported(ews: Fixture) -> None:
    _factory, client = ews
    parent = await _create_html_message(client)
    message = await _create_item_attachment(
        client, parent, "<t:Message><t:Subject>x</t:Subject></t:Message>"
    )
    assert message.findtext(f"{{{NS_M}}}ResponseCode") == "ErrorInvalidArgument"
