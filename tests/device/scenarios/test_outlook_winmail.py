"""Mail from an Outlook sender arrives with a winmail.dat; both devices see the real files.

Catalogue: Mail, "Outlook-sent mail with a winmail.dat". Outlook (and Exchange, for a sender set to
"Rich Text") packs the attachments, and often the body, into one ``application/ms-tnef`` part. Apple
Mail cannot open it, so before this the iPhone and the Mac each showed one useless ``winmail.dat``.
The server now unwraps it at delivery and serves the files the way each device reads them:

* the iPhone (EAS) reads ``airsyncbase:Attachments`` and opens them with ItemOperations;
* macOS Mail (EWS) fetches the message as GetItem ``IdOnly`` + ``IncludeMimeContent`` and never
  reads ``t:Attachments`` (``tests/device/replay/corpus/macos_ews_bringup.jsonl``), so it is served
  a MIME in which the winmail.dat is replaced by the files. A client that asks for an EAS MIME (Type
  4) body gets the same expansion. The message as stored is still the bytes that arrived.
"""

from __future__ import annotations

from email.message import EmailMessage

import tnef_builder as tb
from pyexchangeserver.content.textconv import html_to_text
from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import World, deliver_message, eas_text
from scenarios.mail_flows import (
    iphone_attachments,
    iphone_download,
    iphone_fetch_mime,
    mac_attachments,
    mac_download,
    mac_fetch_mime,
    mac_size,
    mime_leaves,
    outlook_mail,
    stored_mime,
)

PDF = b"%PDF-1.4\n% a small pretend document\n" + bytes(range(256))
PHOTO = b"\xff\xd8\xff\xe0" + b"\x00" * 40 + b"\xff\xd9"


def _descend(element: Element, *tags: str) -> Element:
    for tag in tags:
        found = element.find(tag)
        assert found is not None, f"missing <{tag}>"
        element = found
    return element


def _two_files() -> bytes:
    return tb.tnef(
        tb.file_attachment("Quarterly report.pdf", PDF),
        tb.file_attachment("Team photo.jpg", PHOTO),
        message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)],
    )


# --- the iPhone (EAS) -------------------------------------------------------------------------


async def test_m25_the_iphone_sees_the_real_attachments(world: World) -> None:
    await deliver_message(world, outlook_mail("Q3 numbers", _two_files(), text="See attached."))

    (mail,) = await world.iphone.sync("Inbox")

    attachments = iphone_attachments(mail)
    assert [name for name, _ in attachments] == ["Quarterly report.pdf", "Team photo.jpg"]
    assert "winmail.dat" not in str(mail.data)  # only the unwrapped files are offered
    assert await iphone_download(world.iphone, attachments[0][1]) == PDF
    assert await iphone_download(world.iphone, attachments[1][1]) == PHOTO


async def test_m25_the_text_body_the_sender_wrote_is_left_alone(world: World) -> None:
    await deliver_message(world, outlook_mail("Q3 numbers", _two_files(), text="See attached."))

    (mail,) = await world.iphone.sync("Inbox")

    # The phone asks for HTML; the plain text the sender wrote is served as HTML (escaped, line
    # breaks kept), and reads back as exactly the words Outlook sent.
    assert html_to_text(eas_text(mail, "Body", "Data") or "") == "See attached."


async def test_m25_a_body_only_in_the_tnef_reaches_the_iphone(world: World) -> None:
    # Outlook sent an empty text part; the words are the RTF inside winmail.dat.
    await deliver_message(world, outlook_mail("Only rich text", _two_files(), text=""))

    (mail,) = await world.iphone.sync("Inbox")

    assert html_to_text(eas_text(mail, "Body", "Data") or "") == "hello world"


async def test_m25_a_mime_body_fetch_gets_the_files_too(world: World) -> None:
    raw = outlook_mail("Q3 numbers", _two_files(), text="See attached.")
    await deliver_message(world, raw)
    (mail,) = await world.iphone.sync("Inbox")

    mime, estimated, truncated = await iphone_fetch_mime(world.iphone, mail)

    assert mime != raw and b"winmail.dat" not in mime
    leaves = mime_leaves(mime)
    assert [(name, data) for _, name, data in leaves[1:]] == [
        ("Quarterly report.pdf", PDF),
        ("Team photo.jpg", PHOTO),
    ]
    assert leaves[0][2].strip() == b"See attached."
    # The sizes the phone is told are those of the MIME it was sent.
    assert estimated == len(mime) and not truncated


async def test_m25_a_truncated_mime_fetch_is_sized_by_the_expansion(world: World) -> None:
    raw = outlook_mail("Q3 numbers", _two_files(), text="See attached.")
    await deliver_message(world, raw)
    (mail,) = await world.iphone.sync("Inbox")
    full, _, _ = await iphone_fetch_mime(world.iphone, mail)

    # A Sync asking for the MIME body, cut to 200 bytes.
    folder = world.iphone.folder_id("Inbox")
    first = await world.iphone.eas.sync(folder, "0")
    key = first.find("SyncKey")
    assert key is not None and key.text
    result = await world.iphone.eas.sync(folder, key.text, body_type=4, truncation_size=200)
    body = _descend(result, "Commands", "Add", "ApplicationData", "Body")
    assert _descend(body, "Truncated").text == "1"
    assert int(_descend(body, "EstimatedDataSize").text or "0") == len(full)
    assert len(_descend(body, "Data").text or "") == 200


# --- the Mac (EWS): macOS Mail reads the MIME --------------------------------------------------


async def test_m25_the_mac_gets_the_real_files_in_the_mime(world: World) -> None:
    raw = outlook_mail("Q3 numbers", _two_files(), text="See attached.")
    await deliver_message(world, raw)
    mail = await world.mac.item("inbox", "Q3 numbers")

    mime = await mac_fetch_mime(world.mac, mail)

    leaves = mime_leaves(mime)
    assert [(kind, name, data) for kind, name, data in leaves[1:]] == [
        ("application/pdf", "Quarterly report.pdf", PDF),
        ("image/jpeg", "Team photo.jpg", PHOTO),
    ]
    assert leaves[0][0] == "text/plain" and leaves[0][2].strip() == b"See attached."
    assert b"winmail.dat" not in mime and b"ms-tnef" not in mime


async def test_m25_the_header_block_the_mac_gets_is_the_one_that_arrived(world: World) -> None:
    raw = outlook_mail("Q3 numbers", _two_files(), text="See attached.")
    await deliver_message(world, raw)
    mail = await world.mac.item("inbox", "Q3 numbers")

    mime = await mac_fetch_mime(world.mac, mail)

    top = raw.index(b"\n\n") if b"\r\n\r\n" not in raw else raw.index(b"\r\n\r\n")
    assert mime.startswith(raw[:top])  # every header byte, Message-ID and Date included


async def test_m25_a_body_only_in_the_tnef_is_the_text_part_the_mac_gets(world: World) -> None:
    await deliver_message(world, outlook_mail("Only rich text", _two_files(), text=""))
    mail = await world.mac.item("inbox", "Only rich text")

    leaves = mime_leaves(await mac_fetch_mime(world.mac, mail))

    assert [(kind, name) for kind, name, _ in leaves] == [
        ("text/plain", None),
        ("application/pdf", "Quarterly report.pdf"),
        ("image/jpeg", "Team photo.jpg"),
    ]
    assert leaves[0][2].decode().strip() == "hello world"


async def test_m25_the_size_the_mac_is_told_is_the_size_of_the_mime_it_gets(world: World) -> None:
    raw = outlook_mail("Q3 numbers", _two_files(), text="See attached.")
    await deliver_message(world, raw)
    mail = await world.mac.item("inbox", "Q3 numbers")

    mime = await mac_fetch_mime(world.mac, mail)

    assert await mac_size(world.mac, mail) == len(mime) != len(raw)


async def test_m25_the_attachment_list_and_downloads_work_too(world: World) -> None:
    # Clients that do read t:Attachments (Outlook) get the same files.
    await deliver_message(world, outlook_mail("Q3 numbers", _two_files(), text="See attached."))
    mail = await world.mac.item("inbox", "Q3 numbers")

    attachments = await mac_attachments(world.mac, mail)

    assert [(name, kind) for _, name, kind in attachments] == [
        ("Quarterly report.pdf", "application/pdf"),
        ("Team photo.jpg", "image/jpeg"),
    ]
    assert await mac_download(world.mac, attachments[0][0]) == PDF
    assert await mac_download(world.mac, attachments[1][0]) == PHOTO


# --- what is stored, and what is left alone ---------------------------------------------------


async def test_m25_the_stored_message_is_the_bytes_that_arrived(world: World) -> None:
    raw = outlook_mail("Q3 numbers", _two_files(), text="See attached.")
    await deliver_message(world, raw)

    assert stored_mime(world, "Q3 numbers") == raw  # DKIM/ARC and the relay keep these


async def test_m25_a_winmail_dat_that_cannot_be_read_is_left_as_it_was(world: World) -> None:
    raw = outlook_mail("Broken", b"\x78\x9f\x3e\x22this is not a TNEF stream", text="Hi")
    await deliver_message(world, raw)

    (mail,) = await world.iphone.sync("Inbox")
    on_mac = await world.mac.item("inbox", "Broken")

    assert [name for name, _ in iphone_attachments(mail)] == ["winmail.dat"]
    attachments = await mac_attachments(world.mac, on_mac)
    assert [name for _, name, _ in attachments] == ["winmail.dat"]
    # ... and the MIME both devices can fetch is exactly what arrived.
    assert await mac_fetch_mime(world.mac, on_mac) == raw
    assert (await iphone_fetch_mime(world.iphone, mail))[0] == raw


async def test_m25_a_message_without_a_winmail_dat_is_served_byte_for_byte(world: World) -> None:
    plain = EmailMessage()
    plain["From"] = "Carol <carol@remote.example>"
    plain["To"] = "user-a@example.org"
    plain["Subject"] = "Ordinary"
    plain["Message-ID"] = "<ordinary@remote.example>"
    plain.set_content("Nothing odd here.")
    plain.add_attachment(PDF, maintype="application", subtype="pdf", filename="plan.pdf")
    raw = plain.as_bytes()
    await deliver_message(world, raw)
    (mail,) = await world.iphone.sync("Inbox")
    on_mac = await world.mac.item("inbox", "Ordinary")

    assert await mac_fetch_mime(world.mac, on_mac) == raw
    assert (await iphone_fetch_mime(world.iphone, mail))[0] == raw
    assert await mac_size(world.mac, on_mac) == len(raw)
