"""``ConflictResolution`` and the ChangeKey of an UpdateItem / UpdateFolder.

Phase 5 B2 (owner decision): a stale or ABSENT ChangeKey on an UpdateItem / UpdateFolder is
``ErrorIrresolvableConflict``, so an update is never applied unconditionally by accident. That is
the rule for ``NeverOverwrite`` and ``AutoResolve``. [MS-OXWSCORE] ConflictResolutionType says
``AlwaysOverwrite`` overwrites even if a conflict exists, and the first real-Outlook round found
the server refusing exactly that: an UpdateItem addressed to an occurrence id with no ChangeKey.
An explicit AlwaysOverwrite now writes whatever the key says; the other two stay as strict as
they were.
"""

from __future__ import annotations

from xml.sax.saxutils import quoteattr

import pytest

from pyexchangeserver.ews.soap import NS_M, NS_T
from scenarios.devices import EwsItem, World, occurrence_infos, response_code
from scenarios.test_outlook_occurrence_replies import deliver_outlook_series

STRICT = ("NeverOverwrite", "AutoResolve")


def _change(reference: str, subject: str) -> str:
    return (
        f"<t:ItemChange>{reference}<t:Updates><t:SetItemField>"
        '<t:FieldURI FieldURI="item:Subject"/>'
        f"<t:CalendarItem><t:Subject>{subject}</t:Subject></t:CalendarItem>"
        "</t:SetItemField></t:Updates></t:ItemChange>"
    )


async def _update_item(world: World, resolution: str, reference: str, subject: str) -> str:
    """UpdateItem with ``ConflictResolution=resolution``; the response code of its one message."""
    response = await world.mac.ews.call(
        f'<m:UpdateItem ConflictResolution="{resolution}" MessageDisposition="SaveOnly">'
        f"<m:ItemChanges>{_change(reference, subject)}</m:ItemChanges></m:UpdateItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    return response_code(message)


async def _update_folder(world: World, resolution: str | None, reference: str, name: str) -> str:
    attribute = f' ConflictResolution="{resolution}"' if resolution else ""
    response = await world.mac.ews.call(
        f"<m:UpdateFolder{attribute}><m:FolderChanges><t:FolderChange>{reference}"
        '<t:Updates><t:SetFolderField><t:FieldURI FieldURI="folder:DisplayName"/>'
        f"<t:Folder><t:DisplayName>{name}</t:DisplayName></t:Folder>"
        "</t:SetFolderField></t:Updates></t:FolderChange></m:FolderChanges></m:UpdateFolder>"
    )
    (message,) = response.findall(
        f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateFolderResponseMessage"
    )
    return response_code(message)


async def _series_and_exception(world: World) -> tuple[EwsItem, str]:
    """Outlook's series with its moved 20 Oct occurrence: the master and that exception's id."""
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", "pyx E1")
    return series, occurrence_infos(series, "ModifiedOccurrences")[0]["Id"]


async def _subject_of(world: World, reference: str) -> str | None:
    (message,) = await world.mac.ews.get_item(reference)
    return message.findtext(f".//{{{NS_T}}}Subject")


async def current_key(world: World, item: EwsItem) -> str:
    fresh = next(i for i in await world.mac.items("calendar") if i.item_id == item.item_id)
    return fresh.change_key


# --------------------------------------------------------------------------- #
# UpdateItem
# --------------------------------------------------------------------------- #


async def test_always_overwrite_writes_an_occurrence_id_that_carries_no_change_key(
    world: World,
) -> None:
    series, exception = await _series_and_exception(world)

    code = await _update_item(
        world, "AlwaysOverwrite", f"<t:ItemId Id={quoteattr(exception)}/>", "Retitled"
    )

    assert code == "NoError"
    assert await _subject_of(world, exception) == "Retitled"
    del series


@pytest.mark.parametrize("resolution", STRICT)
async def test_the_other_resolutions_still_refuse_an_occurrence_id_with_no_change_key(
    world: World, resolution: str
) -> None:
    _series, exception = await _series_and_exception(world)

    code = await _update_item(world, resolution, f"<t:ItemId Id={quoteattr(exception)}/>", "Nope")

    assert code == "ErrorIrresolvableConflict"
    assert await _subject_of(world, exception) == "pyx E1"  # untouched


@pytest.mark.parametrize("resolution", ["AlwaysOverwrite", *STRICT])
async def test_the_current_change_key_is_accepted_by_every_resolution(
    world: World, resolution: str
) -> None:
    series, exception = await _series_and_exception(world)
    key = await current_key(world, series)

    code = await _update_item(
        world, resolution, f"<t:ItemId Id={quoteattr(exception)} ChangeKey={quoteattr(key)}/>", "ok"
    )

    assert code == "NoError"


async def test_always_overwrite_writes_over_a_stale_change_key_and_the_others_do_not(
    world: World,
) -> None:
    series, exception = await _series_and_exception(world)
    stale = await current_key(world, series)
    # Somebody else writes first: the key the caller holds is now behind.
    assert (
        await _update_item(
            world,
            "AlwaysOverwrite",
            f"<t:ItemId Id={quoteattr(exception)}/>",
            "Somebody else's",
        )
        == "NoError"
    )
    assert await current_key(world, series) != stale
    reference = f"<t:ItemId Id={quoteattr(exception)} ChangeKey={quoteattr(stale)}/>"

    for resolution in STRICT:
        assert (
            await _update_item(world, resolution, reference, "Stale") == "ErrorIrresolvableConflict"
        )
    assert await _update_item(world, "AlwaysOverwrite", reference, "Mine, regardless") == "NoError"
    assert await _subject_of(world, exception) == "Mine, regardless"


async def test_always_overwrite_also_lifts_the_rule_for_a_plain_item_reference(
    world: World,
) -> None:
    series, _exception = await _series_and_exception(world)
    reference = f"<t:ItemId Id={quoteattr(series.item_id)}/>"

    assert await _update_item(world, "AutoResolve", reference, "x") == "ErrorIrresolvableConflict"
    assert (
        await _update_item(world, "NeverOverwrite", reference, "x") == "ErrorIrresolvableConflict"
    )
    assert await _update_item(world, "AlwaysOverwrite", reference, "Renamed") == "NoError"
    assert (await world.mac.item("calendar", "Renamed")).item_id == series.item_id


async def test_an_occurrence_reference_element_with_no_change_key_follows_the_same_rule(
    world: World,
) -> None:
    series, _exception = await _series_and_exception(world)
    reference = (
        f'<t:OccurrenceItemId RecurringMasterId={quoteattr(series.item_id)} InstanceIndex="1"/>'
    )

    assert (
        await _update_item(world, "NeverOverwrite", reference, "x") == "ErrorIrresolvableConflict"
    )
    assert await _update_item(world, "AlwaysOverwrite", reference, "x") == "NoError"


# --------------------------------------------------------------------------- #
# UpdateFolder
# --------------------------------------------------------------------------- #


async def test_update_folder_is_strict_unless_the_resolution_is_always_overwrite(
    world: World,
) -> None:
    folder = await world.mac.create_folder("Projects")
    reference = f"<t:FolderId Id={quoteattr(folder)}/>"
    stale = f"<t:FolderId Id={quoteattr(folder)} ChangeKey={quoteattr('CK0')}/>"

    # (UpdateFolderType declares no ConflictResolution, so a request without one is the usual case.)
    for resolution in (None, *STRICT):
        assert (
            await _update_folder(world, resolution, reference, "A") == "ErrorIrresolvableConflict"
        )
        assert await _update_folder(world, resolution, stale, "A") == "ErrorIrresolvableConflict"
    assert await _update_folder(world, "AlwaysOverwrite", reference, "Renamed once") == "NoError"
    assert await _update_folder(world, "AlwaysOverwrite", stale, "Renamed twice") == "NoError"
    assert await world.mac.folder("Renamed twice")
