"""A draft with an attachment, saved on the iPhone, keeps its attachment.

Catalogue: Mail, "Draft with attachment added on iPhone". The phone saves the draft into Drafts by
Sync Add carrying ``airsyncbase:Attachments > Add`` ([MS-ASAIRS] 2.2.2.8). What the server owes it
is to keep the file -- so the Mac, which reads the same draft over EWS, sees the attachment with its
name, type and bytes -- and to hand the phone the FileReference it needs to fetch or remove it
([MS-ASEMAIL] 4.4). Before this the attachment was dropped without a trace.
"""

from __future__ import annotations

from scenarios.devices import (
    World,
    accept_change_ack_xsd_gap,
    attachment,
    attachment_removal,
    draft,
)

ITINERARY = b"%PDF-1.4\n% itinerary \x00\xff\n"
PHOTO = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00"


async def test_m18_iphone_draft_attachment_is_visible_on_the_mac(world: World) -> None:
    await world.iphone.add(
        "Drafts",
        draft(
            "Trip plan",
            "Itinerary attached.",
            attachments=[
                attachment("pdf-1", "itinerary.pdf", ITINERARY, content_type="application/pdf")
            ],
        ),
    )

    mail = await world.mac.item("drafts", "Trip plan")
    (file,) = await world.mac.attachments(mail)
    assert (file.name, file.content_type, file.is_inline) == (
        "itinerary.pdf",
        "application/pdf",
        False,
    )
    assert file.content == ITINERARY


async def test_m18_the_iphone_is_given_a_file_reference_for_what_it_attached(world: World) -> None:
    await world.iphone.add(
        "Drafts",
        draft("Trip plan", "x", attachments=[attachment("pdf-1", "itinerary.pdf", ITINERARY)]),
    )

    reference = world.iphone.attachment_refs["pdf-1"]
    assert await world.iphone.fetch_attachment(reference) == ITINERARY


async def test_m18_an_inline_photo_stays_inline(world: World) -> None:
    await world.iphone.add(
        "Drafts",
        draft(
            "Look",
            "<html><body><img src='cid:photo@phone'></body></html>",
            attachments=[
                attachment(
                    "img-1",
                    "IMG_0001.jpg",
                    PHOTO,
                    content_type="image/jpeg",
                    content_id="photo@phone",
                )
            ],
        ),
    )

    (file,) = await world.mac.attachments(await world.mac.item("drafts", "Look"))
    assert file.is_inline and file.content_id == "photo@phone"
    assert file.content == PHOTO


async def test_m18_removing_the_attachment_on_the_iphone_removes_it_from_the_mac(
    world: World,
) -> None:
    server_id = await world.iphone.add(
        "Drafts",
        draft(
            "Trip plan",
            "Two files.",
            attachments=[
                attachment("pdf-1", "itinerary.pdf", ITINERARY, content_type="application/pdf"),
                attachment("img-1", "map.jpg", PHOTO, content_type="image/jpeg"),
            ],
        ),
    )
    mail = await world.mac.item("drafts", "Trip plan")
    assert [a.name for a in await world.mac.attachments(mail)] == ["itinerary.pdf", "map.jpg"]

    # The user taps the PDF's remove button; iOS saves the draft again with the Delete.
    await world.iphone.change(
        "Drafts",
        server_id,
        draft(
            "Trip plan",
            "Two files.",
            attachments=[attachment_removal(world.iphone.attachment_refs["pdf-1"])],
        ),
    )
    mail = await world.mac.item("drafts", "Trip plan")
    assert [a.name for a in await world.mac.attachments(mail)] == ["map.jpg"]

    await world.iphone.change(
        "Drafts",
        server_id,
        draft(
            "Trip plan",
            "No files.",
            attachments=[attachment_removal(world.iphone.attachment_refs["img-1"])],
        ),
    )
    mail = await world.mac.item("drafts", "Trip plan")
    assert await world.mac.attachments(mail) == []


async def test_m18_a_later_save_adds_a_file_and_keeps_the_first(world: World) -> None:
    server_id = await world.iphone.add(
        "Drafts",
        draft("Trip plan", "One.", attachments=[attachment("pdf-1", "itinerary.pdf", ITINERARY)]),
    )

    # Saved again with the subject fixed and a second file; nothing is said about the first.
    result = await world.iphone.change(
        "Drafts",
        server_id,
        draft("Trip plan (final)", "Two.", attachments=[attachment("img-1", "map.jpg", PHOTO)]),
    )

    assert set(result.attachments) == {"img-1"}  # the new file is answered with its FileReference
    assert await world.iphone.fetch_attachment(result.attachments["img-1"]) == PHOTO
    mail = await world.mac.item("drafts", "Trip plan (final)")
    files = await world.mac.attachments(mail)
    assert [(a.name, a.content) for a in files] == [
        ("itinerary.pdf", ITINERARY),
        ("map.jpg", PHOTO),
    ]
    accept_change_ack_xsd_gap()


async def test_m18_a_draft_saved_without_attachments_has_none(world: World) -> None:
    await world.iphone.add("Drafts", draft("Plain", "No files here."))

    mail = await world.mac.item("drafts", "Plain")
    assert await world.mac.attachments(mail) == []
