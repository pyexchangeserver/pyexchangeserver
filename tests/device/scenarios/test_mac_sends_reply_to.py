"""A mail the Mac sends with a Reply-To keeps it all the way to the reader.

Catalogue: Mail, "Reply to a mail with Reply-To goes to Reply-To". The Mac's CreateItem carried
``t:ReplyTo`` but the server never wrote the ``Reply-To`` header, so what left the building (and
what the Sent copy showed) had none: the recipient's iPhone saw no ``email:ReplyTo`` and its reply
went to the sender instead of the address the sender asked for.
"""

from __future__ import annotations

from email.message import EmailMessage
from email.utils import parseaddr

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import DEFAULT_ADDRESS, SECOND_ADDRESS, World
from scenarios.mail_flows import add_iphone, mac_send_mail, relayed_messages

LIST = "dev@lists.example"


async def test_m19_the_recipients_iphone_sees_the_macs_reply_to(world_ab: World) -> None:
    phone_b = await add_iphone(world_ab, SECOND_ADDRESS)

    await mac_send_mail(
        world_ab.mac,
        to=SECOND_ADDRESS,
        subject="[dev] release plan",
        body="Thoughts?",
        reply_to=[("Dev List", LIST)],
    )

    (mail,) = await phone_b.sync("Inbox")
    assert mail.get("ReplyTo") == f"Dev List <{LIST}>"
    assert parseaddr(mail.get("From") or "")[1] == DEFAULT_ADDRESS  # the sender is unchanged


async def test_m19_replying_on_the_iphone_goes_to_the_reply_to_address(world_ab: World) -> None:
    phone_b = await add_iphone(world_ab, SECOND_ADDRESS)
    await mac_send_mail(
        world_ab.mac,
        to=SECOND_ADDRESS,
        subject="[dev] release plan",
        body="Thoughts?",
        reply_to=[("Dev List", LIST)],
    )
    (mail,) = await phone_b.sync("Inbox")

    # iOS addresses the reply composer from email:ReplyTo; the phone then sends what it composed.
    destination = parseaddr(mail.get("ReplyTo") or "")[1]
    reply = EmailMessage()
    reply["From"] = SECOND_ADDRESS
    reply["To"] = destination
    reply["Subject"] = "Re: [dev] release plan"
    reply.set_content("Looks good.")
    await phone_b.eas.send_mail(reply.as_bytes(), client_id="reply-1")

    (_, recipients) = relayed_messages(world_ab)[-1]
    assert recipients == [LIST]


async def test_m19_the_sent_copy_on_the_mac_keeps_the_reply_to(world_ab: World) -> None:
    await mac_send_mail(
        world_ab.mac,
        to="carol@remote.example",
        subject="Plan",
        body="See attached plans.",
        reply_to=[("Dev List", LIST)],
    )

    sent = await world_ab.mac.item("sentitems", "Plan")
    reply_to = sent.node.find(f"{{{NS_T}}}ReplyTo/{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress")
    assert reply_to is not None and reply_to.text == LIST
    # ...and the mail that went out to the world carries the header.
    (wire, envelope) = relayed_messages(world_ab)[-1]
    assert envelope == ["carol@remote.example"]
    assert parseaddr(str(wire["Reply-To"])) == ("Dev List", LIST)


async def test_m19_a_mail_the_mac_sends_without_reply_to_has_none(world_ab: World) -> None:
    phone_b = await add_iphone(world_ab, SECOND_ADDRESS)

    await mac_send_mail(world_ab.mac, to=SECOND_ADDRESS, subject="Hi", body="No list here.")

    (mail,) = await phone_b.sync("Inbox")
    assert mail.get("ReplyTo") is None


async def test_m19_a_draft_the_iphone_edits_still_sends_with_the_reply_to(world: World) -> None:
    """The draft's MIME is rebuilt from the store when the phone changes it; the Reply-To the Mac
    saved it with must survive that, or the mail sent from the Mac loses it after all."""
    await mac_send_mail(
        world.mac,
        to="carol@remote.example",
        subject="Draft plan",
        body="First thoughts.",
        reply_to=[("Dev List", LIST)],
        disposition="SaveOnly",
        folder="drafts",
    )
    (draft,) = await world.iphone.sync("Drafts")

    edit = Element("AirSync", "ApplicationData")
    edit.add(Element("Email", "To", text="carol@remote.example"))
    edit.add(Element("Email", "Subject", text="Draft plan v2"))
    body = edit.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="Second thoughts."))
    await world.iphone.change("Drafts", draft.server_id, edit)

    saved = await world.mac.item("drafts", "Draft plan v2")
    (sent,) = await world.mac.ews.send_item(saved.item_id)
    assert sent.get("ResponseClass") == "Success"
    (wire, envelope) = relayed_messages(world)[-1]
    assert envelope == ["carol@remote.example"]
    assert parseaddr(str(wire["Reply-To"])) == ("Dev List", LIST)
