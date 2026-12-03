"""Windows display-Id <-> IANA key alias table (the Unicode CLDR ``windowsZones`` mapping).

A **bidirectional** table between Windows time zone Ids (the strings Outlook/Windows clients
send in EWS ``m:Ids`` / ``StartTimeZone Id``, e.g. ``"Pacific Standard Time"``) and IANA zone
keys (what this server's :mod:`~pyexchangeserver.ews.operations.getservertimezones` handler
natively serves and :mod:`zoneinfo` loads, e.g. ``"America/Los_Angeles"``).

The mapping itself is the complete CLDR data, vendored as generated Python in
:mod:`pyexchangeserver.content.windows_zones_data` (``scripts/gen_windows_zones.py``; sources
and the Unicode License v3 notice are in that module's header) — no runtime dependency on
``tzlocal``/``babel``/``pytz``:

* Windows Id -> IANA (:func:`iana_for_windows`): the Id's territory-``001`` ("golden") key.
* IANA -> Windows Id (:func:`windows_for_iana`): EVERY listed IANA key, including each member
  of CLDR's multi-zone entries (``type="A B C"``) and tzdata backward-link aliases of a listed
  key (``Asia/Calcutta``, ``US/Pacific``). Not every key is a golden key, so
  ``windows_for_iana(k)`` can name a Windows Id whose golden key is a different city
  (``Europe/Amsterdam`` -> ``W. Europe Standard Time`` -> ``Europe/Berlin``).

``Name``/display strings: Windows' own display names carry a hand-written city list CLDR does
not provide. The 20 zones this server has always served keep their real Windows display
strings (:data:`_CURATED_DISPLAY_NAMES`); every other Id gets a derived
``(UTC+05:30) India Standard Time`` label from the generated data. Clients resolve zones by
Id; the label only fills ``Name``/``TimeZoneName``.

:data:`WINDOWS_TZ` lists every Id, the original 20 first and in their original order (callers
that scan it for "the first zone with these rules" — ``calzone.identify`` — therefore keep
preferring the common zones), the rest alphabetically.
"""

from __future__ import annotations

from typing import NamedTuple

from .windows_zones_data import DERIVED_DISPLAY_NAMES, IANA_TO_WINDOWS, WINDOWS_TO_IANA


class WindowsZone(NamedTuple):
    """One Windows zone: its Id, golden IANA key and display name."""

    windows_id: str
    iana_key: str
    windows_display_name: str


#: The real Windows display strings of the zones this server has always carried, in their
#: original table order (which :data:`WINDOWS_TZ` keeps at the front).
_CURATED_DISPLAY_NAMES: dict[str, str] = {
    "UTC": "(UTC) Coordinated Universal Time",
    "Eastern Standard Time": "(UTC-05:00) Eastern Time (US & Canada)",
    "Central Standard Time": "(UTC-06:00) Central Time (US & Canada)",
    "Mountain Standard Time": "(UTC-07:00) Mountain Time (US & Canada)",
    "Pacific Standard Time": "(UTC-08:00) Pacific Time (US & Canada)",
    "GMT Standard Time": "(UTC+00:00) Dublin, Edinburgh, Lisbon, London",
    "Romance Standard Time": "(UTC+01:00) Brussels, Copenhagen, Madrid, Paris",
    "Tokyo Standard Time": "(UTC+09:00) Osaka, Sapporo, Tokyo",
    "China Standard Time": "(UTC+08:00) Beijing, Chongqing, Hong Kong, Urumqi",
    "AUS Eastern Standard Time": "(UTC+10:00) Canberra, Melbourne, Sydney",
    "W. Europe Standard Time": "(UTC+01:00) Amsterdam, Berlin, Bern, Rome, Stockholm, Vienna",
    "Central Europe Standard Time": "(UTC+01:00) Belgrade, Bratislava, Budapest, Ljubljana, Prague",
    "India Standard Time": "(UTC+05:30) Chennai, Kolkata, Mumbai, New Delhi",
    "SE Asia Standard Time": "(UTC+07:00) Bangkok, Hanoi, Jakarta",
    "Russian Standard Time": "(UTC+03:00) Moscow, St. Petersburg",
    "Hawaiian Standard Time": "(UTC-10:00) Hawaii",
    "Alaskan Standard Time": "(UTC-09:00) Alaska",
    "Atlantic Standard Time": "(UTC-04:00) Atlantic Time (Canada)",
    "New Zealand Standard Time": "(UTC+12:00) Auckland, Wellington",
    "Arabian Standard Time": "(UTC+04:00) Abu Dhabi, Muscat",
}


def _display_name(windows_id: str) -> str:
    return _CURATED_DISPLAY_NAMES.get(windows_id) or DERIVED_DISPLAY_NAMES[windows_id]


def _build_table() -> tuple[WindowsZone, ...]:
    ordered = [*_CURATED_DISPLAY_NAMES, *sorted(set(WINDOWS_TO_IANA) - set(_CURATED_DISPLAY_NAMES))]
    return tuple(WindowsZone(w, WINDOWS_TO_IANA[w], _display_name(w)) for w in ordered)


#: Every Windows zone (one row per Id; each ``iana_key`` and each ``windows_id`` is unique, so
#: the golden mapping round-trips both ways — tests/timezones/test_windows_zones.py).
WINDOWS_TZ: tuple[WindowsZone, ...] = _build_table()

_BY_WINDOWS_ID: dict[str, WindowsZone] = {zone.windows_id: zone for zone in WINDOWS_TZ}


def iana_for_windows(win_id: str) -> str | None:
    """The IANA key a Windows display Id maps to (its golden key), or None when unrecognized."""
    zone = _BY_WINDOWS_ID.get(win_id)
    return zone.iana_key if zone is not None else None


def windows_for_iana(iana_key: str) -> tuple[str, str] | None:
    """The ``(windows_id, windows_display_name)`` an IANA key maps to, or None.

    Covers every key CLDR lists (not only golden keys) and tzdata aliases of them.
    """
    windows_id = IANA_TO_WINDOWS.get(iana_key)
    if windows_id is None:
        return None
    return windows_id, _BY_WINDOWS_ID[windows_id].windows_display_name


def is_golden_key(iana_key: str) -> bool:
    """True when ``iana_key`` is the representative key of its Windows Id."""
    windows_id = IANA_TO_WINDOWS.get(iana_key)
    return windows_id is not None and _BY_WINDOWS_ID[windows_id].iana_key == iana_key
