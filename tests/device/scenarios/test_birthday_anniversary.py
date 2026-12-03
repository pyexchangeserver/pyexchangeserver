"""Birthday + anniversary in UTC+1: the same date everywhere, no day shift.

Catalogue: Contacts, "Birthday + anniversary in UTC+1 (no day shift) -> same date". A birthday is
a calendar DATE, carried by every protocol as a dateTime. A device in UTC+1 writes the 17th as
the instant its local midnight is, 16th 23:00 UTC; read as a UTC instant that is the 16th, and
each trip across protocols moved the date. The server keeps the date the device meant.
"""

from __future__ import annotations

from scenarios.devices import World, card, eas_fields, mac_update_ok, set_field

#: The 17th of May 1990 as each kind of client writes it.
UTC_MIDNIGHT = "1990-05-17T00:00:00Z"
UTC_PLUS_ONE_LOCAL_MIDNIGHT = "1990-05-16T23:00:00Z"
#: ... and as the phone's EAS stores / sends it.
EAS_MIDNIGHT = "1990-05-17T00:00:00.000Z"
EAS_PLUS_ONE_LOCAL_MIDNIGHT = "1990-05-16T23:00:00.000Z"


def _dates(birthday: str, anniversary: str) -> str:
    return (
        f"<t:GivenName>Grace</t:GivenName><t:Birthday>{birthday}</t:Birthday>"
        f"<t:Surname>Hopper</t:Surname><t:WeddingAnniversary>{anniversary}</t:WeddingAnniversary>"
    )


async def test_k06_mac_in_utc_plus_one_to_iphone_and_back(world: World) -> None:
    await world.mac.create("Contact", _dates(UTC_PLUS_ONE_LOCAL_MIDNIGHT, "2012-09-02T23:00:00Z"))

    (phone,) = await world.iphone.sync("Contacts")
    assert phone.get("Birthday") == EAS_MIDNIGHT  # the 17th, not the 16th
    assert phone.get("Anniversary") == "2012-09-03T00:00:00.000Z"

    (back,) = await world.mac.items("contacts")  # EWS -> EAS -> EWS
    assert back.fields["Birthday"] == UTC_MIDNIGHT
    assert back.fields["WeddingAnniversary"] == "2012-09-03T00:00:00Z"


async def test_k06_mac_writing_midnight_utc_keeps_its_date(world: World) -> None:
    await world.mac.create("Contact", _dates(UTC_MIDNIGHT, "2012-09-03T00:00:00Z"))

    (phone,) = await world.iphone.sync("Contacts")
    assert phone.get("Birthday") == EAS_MIDNIGHT
    (back,) = await world.mac.items("contacts")
    assert back.fields["Birthday"] == UTC_MIDNIGHT


async def test_k06_iphone_dates_reach_the_mac_whichever_midnight_it_wrote(world: World) -> None:
    await world.iphone.add(
        "Contacts",
        card(
            {
                "FirstName": "Alan",
                "Birthday": EAS_PLUS_ONE_LOCAL_MIDNIGHT,
                "Anniversary": EAS_MIDNIGHT,
            }
        ),
    )

    (on_mac,) = await world.mac.items("contacts")
    assert on_mac.fields["Birthday"] == UTC_MIDNIGHT
    assert on_mac.fields["WeddingAnniversary"] == UTC_MIDNIGHT


async def test_k06_the_phones_own_value_is_never_rewritten_by_the_trip(world: World) -> None:
    """EAS is stored as the client sent it (an interop suite compares it verbatim): only the EWS
    reading and writing interpret the instant as a date."""
    server_id = await world.iphone.add(
        "Contacts", card({"FirstName": "Alan", "Birthday": EAS_PLUS_ONE_LOCAL_MIDNIGHT})
    )
    await world.mac.items("contacts")
    await world.iphone.resync("Contacts")
    (phone,) = world.iphone.view("Contacts")
    assert phone.server_id == server_id
    assert eas_fields(phone)["Birthday"] == EAS_PLUS_ONE_LOCAL_MIDNIGHT


async def test_k06_editing_the_dates_on_the_mac(world: World) -> None:
    await world.mac.create("Contact", _dates(UTC_MIDNIGHT, UTC_MIDNIGHT))
    await world.iphone.sync("Contacts")
    (on_mac,) = await world.mac.items("contacts")

    await mac_update_ok(
        world.mac,
        on_mac,
        set_field("contacts:Birthday", "<t:Birthday>1991-01-01T23:00:00Z</t:Birthday>"),
        set_field(
            "contacts:WeddingAnniversary",
            "<t:WeddingAnniversary>2013-12-30T23:00:00Z</t:WeddingAnniversary>",
        ),
    )

    (phone,) = (await world.iphone.sync("Contacts")).changed
    assert eas_fields(phone)["Birthday"] == "1991-01-02T00:00:00.000Z"
    assert eas_fields(phone)["Anniversary"] == "2013-12-31T00:00:00.000Z"
