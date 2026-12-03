"""q1-01: a Windows zone Id a client names comes back as given (MS-OXWSMTGS StartTimeZoneId).

Several Windows Ids share one set of rules (Greenwich Standard Time / UTC / GMT Standard Time in
winter); the Id the client wrote must survive the store -> read round trip, and the Id an iMIP
invitation implies (its IANA TZID) must name the same Windows Id on the attendee's copy.
"""

from __future__ import annotations

import pytest

from pyexchangeserver.content.calzone import (
    WINDOWS_TZ,
    iana_for_zone,
    identify,
    zone_for_name,
    zone_from_blob,
)
from pyexchangeserver.ews import timezones

IDS = [row.windows_id for row in WINDOWS_TZ]


@pytest.mark.parametrize("windows_id", IDS)
def test_every_windows_id_round_trips_through_the_stored_blob(windows_id: str) -> None:
    zone = timezones.zone_from_id(windows_id, 2026)
    assert zone is not None
    stored = zone_from_blob(zone.blob)
    assert stored is not None
    assert identify(stored, 2026).id == windows_id


@pytest.mark.parametrize("windows_id", ["Greenwich Standard Time", "UTC", "GMT Standard Time"])
def test_ids_that_share_rules_keep_their_own_name(windows_id: str) -> None:
    zone = timezones.zone_from_id(windows_id, 2026)
    assert zone is not None
    assert identify(zone, 2026).id == windows_id


def test_greenwich_goes_out_as_its_iana_tzid_and_comes_back_as_greenwich() -> None:
    zone = timezones.zone_from_id("Greenwich Standard Time", 2026)
    assert zone is not None
    tzid = iana_for_zone(zone)
    assert tzid == "Atlantic/Reykjavik"
    back = zone_for_name(tzid, 2026)
    assert back is not None
    assert identify(back, 2026).id == "Greenwich Standard Time"
