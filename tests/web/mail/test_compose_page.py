"""The composer as a person uses it: the shipped ``compose.js`` on the panel the server sent, its
requests made on the real server (``composer.py``). What the panel says has to be what is stored
and what is sent, whatever order the answers come in and whatever goes wrong on the way."""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select

from pyexchangeserver.store import Item, OutboundMessage, SpecialFolder, session_scope
from pyexchangeserver.store.service import folder_by_role

from ..jsrunner import NO_RUNTIME, NODE
from .composer import ATTACH, composer
from .helpers import Mail

pytestmark = pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)

FAR = "far@example.invalid"


def stored(mail: Mail, role: SpecialFolder = SpecialFolder.DRAFTS) -> list[dict[str, Any]]:
    """The messages in a role folder: the draft as every device has it, or what was sent."""
    with session_scope(mail.harness.factory) as session:
        folder = folder_by_role(session, mail.mailbox_id, role)
        assert folder is not None
        return [
            {
                "mid": item.mid,
                "subject": item.subject,
                "body": item.body or "",
                "to": [r.email_address for r in item.recipients if int(r.recipient_type) == 1],
                "files": [a.name for a in sorted(item.attachments, key=lambda a: a.attach_number)],
            }
            for item in session.scalars(
                select(Item).where(Item.folder_id == folder.id).order_by(Item.id)
            )
        ]


def sent(mail: Mail) -> list[dict[str, Any]]:
    return stored(mail, SpecialFolder.SENT)


async def test_a_mail_with_a_file_is_written_saved_and_sent(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await page.to(FAR)
        await page.subject("Lunch")
        await page.write("<div>Noon?</div>")
        await page.tick(6)
        assert page.status == "Draft saved"
        assert [(d["subject"], d["to"]) for d in stored(mail)] == [("Lunch", [FAR])]
        await page.attach(("menu.pdf", b"%PDF menu"), kind="application/pdf")
        assert page.attached == ["menu.pdf"]
        await page.press("send")
        assert page.toasts == ["Message sent"] and not page.open
    assert stored(mail) == []
    (message,) = sent(mail)
    assert message["files"] == ["menu.pdf"] and "Noon?" in message["body"]
    with session_scope(harness.factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert json.loads(queued.envelope_to) == [FAR]


async def test_the_name_and_the_type_of_a_file_go_up_in_fields_of_their_own(mail_web) -> None:
    """What a browser does to a name in the header of the file's part cannot be undone."""
    harness, mail = mail_web
    name = '24" monitor; new; "best".pdf'
    async with composer(harness) as page:
        await page.to(FAR)
        await page.attach((name, b"%PDF"), kind="application/pdf")
        (upload,) = page.posted(ATTACH)
        assert upload.parts[-1][0] == "file" and upload.parts[-1][1]["name"] == "file"
        assert (upload.fields["file_name"], upload.fields["file_type"]) == (name, "application/pdf")
        assert page.attached == [name]
    assert stored(mail)[0]["files"] == [name]
