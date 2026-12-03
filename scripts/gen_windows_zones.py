"""Regenerate ``src/pyexchangeserver/content/windows_zones_data.py``.

The generated module is the Unicode CLDR ``windowsZones`` mapping between Windows time zone
Ids (``Pacific Standard Time``) and IANA keys (``America/Los_Angeles``), vendored as plain
Python data so the server has no runtime dependency on ``tzlocal``/``babel``/``pytz``.

Two things are produced:

* ``WINDOWS_TO_IANA`` — each Windows Id to its territory-``001`` ("golden") IANA key, the one
  zone CLDR designates as the Id's representative;
* ``IANA_TO_WINDOWS`` — EVERY listed IANA key (including all members of the multi-zone
  ``type="A B C"`` entries, and the tzdata backward-link aliases of any listed key) to its
  Windows Id.

Run from the repository root, then format::

    uv run python scripts/gen_windows_zones.py            # from the installed packages
    uv run python scripts/gen_windows_zones.py --cldr windowsZones.xml   # from CLDR itself
    uv run ruff format src/pyexchangeserver/content/windows_zones_data.py

``--cldr FILE`` is the authoritative path: download
https://raw.githubusercontent.com/unicode-org/cldr/main/common/supplemental/windowsZones.xml
(Unicode License v3) and pass it in. Without it the data is taken from the CLDR-derived tables
the dev environment already carries — ``tzlocal.windows_tz`` (MIT; generated from CLDR) as the
primary and ``exchangelib.winzone.CLDR_TO_MS_TIMEZONE_MAP`` (BSD-2-Clause; CLDR 2021a base plus
later additions) for any zone the primary lacks. Either way golden keys that tzdata now lists
as a *backward link* (``Asia/Calcutta``) are replaced by their canonical target
(``Asia/Kolkata``), and the Windows Id ``UTC`` keeps the key ``UTC`` (what this server has always
used), so the output is stable across regenerations.
"""

from __future__ import annotations

import argparse
import re
import textwrap
import zoneinfo
from datetime import datetime
from importlib import metadata
from pathlib import Path

from defusedxml import ElementTree as SafeET

OUTPUT = (
    Path(__file__).resolve().parent.parent / "src/pyexchangeserver/content/windows_zones_data.py"
)
TZDATA_ZI = Path("/usr/share/zoneinfo/tzdata.zi")

#: The Windows Id whose golden key stays the short ``UTC`` (CLDR says ``Etc/UTC``).
_UTC_ID = "UTC"

_UNICODE_LICENSE = """\
UNICODE LICENSE V3

COPYRIGHT AND PERMISSION NOTICE

Copyright © 1991-2025 Unicode, Inc.

NOTICE TO USER: Carefully read the following legal agreement. BY DOWNLOADING, INSTALLING,
COPYING OR OTHERWISE USING DATA FILES, AND/OR SOFTWARE, YOU UNEQUIVOCALLY ACCEPT, AND AGREE
TO BE BOUND BY, ALL OF THE TERMS AND CONDITIONS OF THIS AGREEMENT. IF YOU DO NOT AGREE, DO
NOT DOWNLOAD, INSTALL, COPY, DISTRIBUTE OR USE THE DATA FILES OR SOFTWARE.

Permission is hereby granted, free of charge, to any person obtaining a copy of data files
and any associated documentation (the "Data Files") or software and any associated
documentation (the "Software") to deal in the Data Files or Software without restriction,
including without limitation the rights to use, copy, modify, merge, publish, distribute,
and/or sell copies of the Data Files or Software, and to permit persons to whom the Data
Files or Software are furnished to do so, provided that either (a) this copyright and
permission notice appear with all copies of the Data Files or Software, or (b) this
copyright and permission notice appear in associated Documentation.

THE DATA FILES AND SOFTWARE ARE PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
PARTICULAR PURPOSE AND NONINFRINGEMENT OF THIRD PARTY RIGHTS. IN NO EVENT SHALL THE COPYRIGHT
HOLDER OR HOLDERS INCLUDED IN THIS NOTICE BE LIABLE FOR ANY CLAIM, OR ANY SPECIAL INDIRECT OR
CONSEQUENTIAL DAMAGES, OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS,
WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF OR IN
CONNECTION WITH THE USE OR PERFORMANCE OF THE DATA FILES OR SOFTWARE.

Except as contained in this notice, the name of a copyright holder shall not be used in
advertising or otherwise to promote the sale, use or other dealings in these Data Files or
Software without prior written authorization of the copyright holder.
"""


# --------------------------------------------------------------------------- #
# Sources
# --------------------------------------------------------------------------- #


def parse_cldr_xml(text: bytes) -> tuple[dict[str, str], dict[str, str], str]:
    """``(windows -> golden iana, iana -> windows, source note)`` from windowsZones.xml.

    ``<mapZone other="Windows Id" territory="001" type="Golden/Zone"/>`` names the golden key;
    every ``type`` (a space-separated list for multi-zone entries) names IANA keys of that Windows
    Id. A key listed under several entries keeps the territory-001 one, else the first.
    """
    root = SafeET.fromstring(text)
    holder = root.find("windowsZones/mapTimezones")
    if holder is None:
        raise ValueError("not a CLDR windowsZones.xml (no windowsZones/mapTimezones)")
    golden: dict[str, str] = {}
    iana_to_windows: dict[str, str] = {}
    for zone in holder.findall("mapZone"):
        windows = zone.get("other") or ""
        territory = zone.get("territory") or ""
        keys = (zone.get("type") or "").split()
        if not windows or not keys:
            continue
        if territory == "001":
            golden[windows] = keys[0]
        for key in keys:
            if territory == "001" or key not in iana_to_windows:
                iana_to_windows[key] = windows
    note = (
        f"CLDR windowsZones.xml (typeVersion {holder.get('typeVersion')}, "
        f"otherVersion {holder.get('otherVersion')})"
    )
    return golden, iana_to_windows, note


def from_installed_packages() -> tuple[dict[str, str], dict[str, str], str]:
    """The same three values from tzlocal (primary) and exchangelib (supplement)."""
    from exchangelib import winzone
    from tzlocal import windows_tz

    golden = dict(windows_tz.win_tz)
    iana_to_windows = {key: win for key, win in windows_tz.tz_win.items() if key}
    for key, (windows, _territory) in winzone.CLDR_TO_MS_TIMEZONE_MAP.items():
        iana_to_windows.setdefault(key, windows)
    for windows, key in winzone.MS_TIMEZONE_TO_IANA_MAP.items():
        if windows.startswith("tzone://"):
            continue
        golden.setdefault(windows, key)
    note = (
        f"tzlocal {metadata.version('tzlocal')} windows_tz (MIT; generated from CLDR) + "
        f"exchangelib {metadata.version('exchangelib')} CLDR_TO_MS_TIMEZONE_MAP "
        "(BSD-2-Clause; CLDR 2021a base) for zones the former lacks"
    )
    return golden, iana_to_windows, note


# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #


def tzdata_links() -> dict[str, str]:
    """tzdata backward links: ``link name -> canonical target`` (from tzdata.zi)."""
    links: dict[str, str] = {}
    for line in TZDATA_ZI.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^L (\S+) (\S+)$", line)
        if match:
            links[match[2]] = match[1]
    return links


def normalise(
    golden: dict[str, str], iana_to_windows: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    available = zoneinfo.available_timezones()
    links = tzdata_links()
    for _ in range(3):  # a link of a link
        for windows, key in list(golden.items()):
            target = links.get(key)
            if target is not None and target in available:
                golden[windows] = target
    golden[_UTC_ID] = "UTC"
    # Aliases: a tzdata link inherits its target's Windows Id, and a target its link's.
    for link, target in links.items():
        if link in iana_to_windows and target not in iana_to_windows:
            iana_to_windows[target] = iana_to_windows[link]
        elif target in iana_to_windows and link not in iana_to_windows:
            iana_to_windows[link] = iana_to_windows[target]
    for windows, key in golden.items():
        iana_to_windows.setdefault(key, windows)
    iana_to_windows = {k: v for k, v in iana_to_windows.items() if k in available}
    missing = sorted(w for w, k in golden.items() if k not in available)
    if missing:
        raise SystemExit(f"golden keys unknown to zoneinfo for: {missing}")
    return dict(sorted(golden.items())), dict(sorted(iana_to_windows.items()))


def standard_offset_label(key: str) -> str:
    """``UTC±hh:mm`` of the zone's standard time (the lower of its January/July offsets)."""
    zone = zoneinfo.ZoneInfo(key)
    offsets = [datetime(2026, month, 1, 12, tzinfo=zone).utcoffset() for month in (1, 7)]
    minutes = int(min(o.total_seconds() for o in offsets if o is not None) // 60)
    sign = "+" if minutes >= 0 else "-"
    return f"UTC{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def derived_display_names(golden: dict[str, str]) -> dict[str, str]:
    """A label per Windows Id: ``(UTC+05:30) India Standard Time``.

    Windows' own display strings carry a hand-written city list that CLDR does not; the
    labels here are derived (standard offset + the Id) and live only in ``Name`` attributes —
    clients resolve zones by Id.
    """
    names: dict[str, str] = {}
    for windows, key in golden.items():
        label = standard_offset_label(key)
        match = re.fullmatch(r"UTC([+-]\d\d)", windows)
        text = f"Coordinated Universal Time{match[1]}" if match else windows
        names[windows] = f"({label}) {text}"
    return names


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


def render(
    golden: dict[str, str], iana_to_windows: dict[str, str], names: dict[str, str], note: str
) -> str:
    license_lines = "\n".join(f"# {line}".rstrip() for line in _UNICODE_LICENSE.splitlines())

    def block(name: str, mapping: dict[str, str]) -> str:
        rows = "".join(f"    {key!r}: {value!r},\n" for key, value in mapping.items())
        return f"{name}: dict[str, str] = {{\n{rows}}}\n"

    return (
        f'"""Windows time zone Id <-> IANA key mapping, vendored from Unicode CLDR.\n\n'
        f"GENERATED FILE — do not edit by hand. Regenerate with ``scripts/gen_windows_zones.py``\n"
        f"(see that script's docstring for the exact commands).\n\n"
        f"Source: {textwrap.fill(note, width=90, subsequent_indent='  ')}.\n"
        f"Data: Unicode CLDR ``common/supplemental/windowsZones.xml``, © Unicode, Inc.,\n"
        f"distributed under the Unicode License v3 (SPDX: Unicode-3.0,\n"
        f"https://www.unicode.org/license.txt), reproduced below as the licence requires.\n"
        f"Derived normalisation (see the script): tzdata backward links resolved, "
        f'tzdata {metadata.version("tzdata")}.\n"""\n\n'
        f"from __future__ import annotations\n\n"
        f"{license_lines}\n\n"
        f"#: Windows Id -> its territory-001 (golden) IANA key.\n"
        f"{block('WINDOWS_TO_IANA', golden)}\n"
        f"#: Every listed IANA key (multi-zone entries, tzdata aliases) -> Windows Id.\n"
        f"{block('IANA_TO_WINDOWS', iana_to_windows)}\n"
        f"#: Derived ``Name`` label per Windows Id, e.g. ``(UTC+05:30) India Standard Time``.\n"
        f"{block('DERIVED_DISPLAY_NAMES', names)}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Regenerate content/windows_zones_data.py")
    parser.add_argument("--cldr", type=Path, help="a CLDR windowsZones.xml (authoritative source)")
    args = parser.parse_args()
    if args.cldr is not None:
        golden, iana_to_windows, note = parse_cldr_xml(args.cldr.read_bytes())
    else:
        golden, iana_to_windows, note = from_installed_packages()
    golden, iana_to_windows = normalise(golden, iana_to_windows)
    names = derived_display_names(golden)
    OUTPUT.write_text(render(golden, iana_to_windows, names, note), encoding="utf-8")
    print(f"wrote {OUTPUT} ({len(golden)} Windows Ids, {len(iana_to_windows)} IANA keys)")


if __name__ == "__main__":
    main()
