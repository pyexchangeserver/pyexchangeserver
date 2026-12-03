"""An address with a NUL or line break never reaches the relay's RCPT TO.

Catalogue: Mail, "To + Cc + Bcc to several recipients". Companion to the audit in
``tests/smtp/test_envelope_line_breaks.py``: the same hostile To header, sent through the real EAS
SendMail and EWS raw-MimeContent CreateItem / SaveOnly + SendItem paths, queues only the clean
addresses.
"""

from __future__ import annotations

from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import DEFAULT_ADDRESS, World
from scenarios.mail_flows import relayed_messages

_HOSTILE = (
    f"From: {DEFAULT_ADDRESS}\r\n"
    "To: bad@remote.example\x00, fine@remote.example\r\n"
    "Subject: hostile\r\n\r\nbody\r\n"
).encode()


def _envelopes(world: World) -> list[str]:
    return [address for _, envelope in relayed_messages(world) for address in envelope]


async def test_m16_eas_sendmail_queues_only_the_clean_address(world: World) -> None:
    await world.iphone.eas.send_mail(_HOSTILE, client_id="hostile-1")

    assert _envelopes(world) == ["fine@remote.example"]


async def test_m16_ews_raw_createitem_queues_only_the_clean_address(world: World) -> None:
    (created,) = await world.mac.ews.create_item("SendOnly", mime=_HOSTILE)

    assert created.get("ResponseClass") == "Success"
    assert _envelopes(world) == ["fine@remote.example"]


async def test_m16_ews_senditem_of_a_saved_draft_queues_only_the_clean_address(
    world: World,
) -> None:
    (saved,) = await world.mac.ews.create_item("SaveOnly", mime=_HOSTILE, saved_folder="drafts")
    item_id = saved.find(f".//{{{NS_T}}}ItemId")
    assert item_id is not None

    (sent,) = await world.mac.ews.send_item(item_id.get("Id") or "")

    assert sent.get("ResponseClass") == "Success"
    assert _envelopes(world) == ["fine@remote.example"]
