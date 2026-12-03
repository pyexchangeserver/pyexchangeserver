"""The mail elements Exchange always sends, the flag round trip and embedded messages.

Unit level, no server: a transient ``Item`` through ``serialize_email`` and the flag helpers the
Sync handler uses.
"""

from __future__ import annotations

import json

from pyexchangeserver.eas.dataclasses.email import (
    _apply_flag,
    _content_class,
    _serialize_attachments,
    _serialize_flag,
    serialize_email,
)
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import Attachment, Item, ItemProperty, Recipient, RecipientType
from pyexchangeserver.store.constants import PT_UNICODE


def _tag(body: Element, tag: str) -> str | None:
    node = body.find(tag)
    return node.text if node is not None else None


def _mail(*, cls: str = "IPM.Note") -> Item:
    return Item(native_body_type=1, body="hello", message_class=cls, subject="Subject")


# --- the elements Exchange always sends --------------------------------------------------


_FLAG = {
    "Subject": "Follow up",
    "Status": "2",
    "FlagType": "Flag for follow up",
    "StartDate": "2026-10-14T00:00:00.000Z",
    "DueDate": "2026-10-16T00:00:00.000Z",
    "UtcStartDate": "2026-10-14T07:00:00.000Z",
    "UtcDueDate": "2026-10-16T07:00:00.000Z",
    "ReminderSet": "1",
    "ReminderTime": "2026-10-16T08:00:00.000Z",
    "OrdinalDate": "2026-10-14T09:30:00.000Z",
    "SubOrdinalDate": "5555555",
}


def _delivered_like(
    subject: str, *, to: bool = True, cpid: int | None = None, cls: str = "IPM.Note"
) -> Item:
    item = _mail(cls=cls)
    item.subject = subject
    item.internet_cpid = cpid
    item.recipients.append(
        Recipient(
            recipient_type=RecipientType.ORIG, email_address="a@example.net", display_name="A"
        )
    )
    if to:
        item.recipients.append(
            Recipient(
                recipient_type=RecipientType.TO, email_address="b@example.com", display_name="Bee"
            )
        )
    return item


def test_thread_topic_display_to_internet_cpid_and_content_class_are_always_sent() -> None:
    app = serialize_email(_delivered_like("Re: Fwd: Weekly plan", to=False), [])
    assert _tag(app, "ThreadTopic") == "Weekly plan"
    assert app.find("DisplayTo") is not None and not (_tag(app, "DisplayTo") or "")
    assert app.find("To") is None  # a To that does not exist is still not made up
    assert _tag(app, "InternetCPID") == "65001"
    assert _tag(app, "ContentClass") == "urn:content-classes:message"

    with_to = serialize_email(_delivered_like("Plan", cpid=1252), [])
    assert _tag(with_to, "DisplayTo") == "Bee"
    assert _tag(with_to, "InternetCPID") == "1252"


def test_meeting_messages_are_calendar_messages() -> None:
    for cls in (
        "IPM.Schedule.Meeting.Request",
        "IPM.Schedule.Meeting.Canceled",
        "IPM.Schedule.Meeting.Resp.Pos",
    ):
        assert _content_class(_mail(cls=cls)) == "urn:content-classes:calendarmessage"
    assert _content_class(_mail(cls="IPM.Note")) == "urn:content-classes:message"


# --- the flag round trip keeps every child -----------------------------------------


def test_every_flag_child_a_client_sends_is_stored_and_served() -> None:
    sent = Element("Email", "Flag")
    for tag, value in _FLAG.items():
        sent.add(
            Element("Tasks" if tag not in ("Status", "FlagType") else "Email", tag, text=value)
        )
    item = Item(message_class="IPM.Note")
    _apply_flag(item, sent)
    served = _serialize_flag(item)
    assert {c.tag: c.text for c in served.children} == _FLAG
    # in the schema's listed order, with the Tasks-namespaced ones as tasks: refs
    assert [c.tag for c in served.children] == [
        "Subject",
        "Status",
        "FlagType",
        "StartDate",
        "DueDate",
        "UtcStartDate",
        "UtcDueDate",
        "ReminderSet",
        "ReminderTime",
        "OrdinalDate",
        "SubOrdinalDate",
    ]
    assert {c.tag: c.ns for c in served.children}["DueDate"] == "Tasks"
    assert {c.tag: c.ns for c in served.children}["Status"] == "Email"


def test_a_completed_flag_keeps_its_completion_times() -> None:
    sent = Element("Email", "Flag")
    sent.add(Element("Email", "Status", text="1"))
    sent.add(Element("Email", "FlagType", text="Flag for follow up"))
    sent.add(Element("Tasks", "DateCompleted", text="2026-10-14T10:00:00.000Z"))
    sent.add(Element("Email", "CompleteTime", text="2026-10-14T10:00:00.000Z"))
    item = Item(message_class="IPM.Note")
    _apply_flag(item, sent)
    assert [c.tag for c in _serialize_flag(item).children] == [
        "Status",
        "FlagType",
        "DateCompleted",
        "CompleteTime",
    ]


def test_clearing_a_flag_leaves_the_empty_container() -> None:
    item = Item(message_class="IPM.Note")
    item.properties.append(
        ItemProperty(prop_key="eas:Email:_flag", prop_type=PT_UNICODE, value_text=json.dumps(_FLAG))
    )
    _apply_flag(item, Element("Email", "Flag"))
    assert _serialize_flag(item).children == []


# --- an embedded message is Method 5 -----------------------------------------------


def test_a_forwarded_message_attachment_is_an_embedded_message() -> None:
    item = Item(message_class="IPM.Note", mid=7)
    item.attachments.append(
        Attachment(
            attach_number=0,
            name="Budget.eml",
            content_type="message/rfc822",
            content=b"x",
            size=1,
            method=1,
        )
    )
    item.attachments.append(
        Attachment(
            attach_number=1,
            name="a.pdf",
            content_type="application/pdf",
            content=b"y",
            size=1,
            method=1,
        )
    )
    methods = [_tag(node, "Method") for node in _serialize_attachments(item).children]
    assert methods == ["5", "1"]
