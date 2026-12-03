"""A mail with a Reply-To (a mailing list) is answered to the Reply-To.

Catalogue: Mail, "Reply to a mail with Reply-To (mailing list) goes to Reply-To". The reply is
composed on the device; what the server owes it is the address to compose it to -- EAS
``email:ReplyTo`` ([MS-ASEMAIL] 2.2.2.66) for the iPhone, ``t:ReplyTo`` for the Mac. Without it
the phone answers the list's *sender*, a person who never asked to hear back.
"""

from __future__ import annotations

from email.message import EmailMessage

from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import World, deliver_message


def _list_mail() -> bytes:
    message = EmailMessage()
    message["From"] = "Carol Example <carol@remote.example>"
    message["To"] = "user-a@example.org"
    message["Reply-To"] = "Dev List <dev@lists.example>"
    message["Subject"] = "[dev] release plan"
    message["Date"] = "Tue, 21 Jul 2026 09:30:00 +0000"
    message["Message-ID"] = "<release-plan@lists.example>"
    message.set_content("Thoughts?")
    return message.as_bytes()


async def test_m19_iphone_replies_to_the_list(world: World) -> None:
    await deliver_message(world, _list_mail())

    (mail,) = await world.iphone.sync("Inbox")
    assert mail.get("ReplyTo") == "Dev List <dev@lists.example>"
    assert mail.get("From") == "Carol Example <carol@remote.example>"  # unchanged


async def test_m19_mac_replies_to_the_list(world: World) -> None:
    await deliver_message(world, _list_mail())

    mail = await world.mac.item("inbox", "[dev] release plan")
    reply_to = mail.node.find(f"{{{NS_T}}}ReplyTo/{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress")
    assert reply_to is not None and reply_to.text == "dev@lists.example"


async def test_m19_a_mail_without_reply_to_has_none(world: World) -> None:
    await world.deliver_mail("Plain mail")

    (mail,) = await world.iphone.sync("Inbox")
    assert mail.get("ReplyTo") is None
