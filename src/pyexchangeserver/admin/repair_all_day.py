"""``pyexchange-admin repair-all-day`` -- all-day events stored before the date model.

Audit X-01: an all-day event is stored as a DATE RANGE (``StartTime`` /
``EndTime`` at midnight ``Z``) plus the zone its client gave. Until then a Mac's all-day event was
stored as the INSTANTS of its local midnight (``20261021T230000Z`` for 22 October in London) with
the zone dropped, so an iPhone read the 21st. Every reader now finds the date such a row stands
for (:func:`~pyexchangeserver.content.allday.floating_span`), but a phone that already holds the
old copy keeps it until the item changes, and a recurring series cannot be moved by a reader at all
(its occurrences' keys were stepped from the stored instants). This command writes the rows in the
new form, so each phone is sent the corrected event once.

For each all-day appointment of one mailbox whose times are not bare midnights:

* the DATES are the nearest local midnights of the zone it can find -- the stored ``Timezone``,
  else the zone the Mac recorded beside it (``CalendarTimeZone``, an IANA key it sends with every
  event it creates), else UTC (the nearest midnight is the right day for any zone within twelve
  hours either side of UTC);
* a zone found only in that Mac property is stored as the item's ``Timezone`` -- the zone the
  client gave -- so EWS goes on serving the same instants it always did (now with the zone named);
* a RECURRING series is moved by the same shift: the series' occurrence keys (the stored exceptions'
  InstanceIds) move with its start, and an exception's own times become dates. A series whose
  exceptions cannot all be moved is left alone and reported (a look is cheaper than a lost edit).

Never touched: a row whose times are already bare midnights (an iPhone's, an invitation's, every
event written since the model), anything that is not an all-day appointment, and the item's other
properties. A repaired item gets a new change number through the store's normal path, so EAS sends a
``Change`` and EWS an ``Update``. It is a DRY RUN unless ``--apply``, in short transactions (the
batch is read in one, written in another that first checks the item has not changed since), and a
second run changes nothing.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..content import allday
from ..content.calzone import CalendarZone, zone_for_name, zone_from_blob
from ..content.recurrence import canonical_instance_id, parse_instant
from ..eas.dataclasses.calendar import EXCEPTIONS_KEY, RECURRENCE_KEY
from ..store import Folder, Item, session_scope
from ..store.properties import apply_property_changes
from ..store.service import touch_item

DEFAULT_BATCH_SIZE = 25
DEFAULT_LIMIT = 1000

_START, _END = "eas:Calendar:StartTime", "eas:Calendar:EndTime"
_ALL_DAY, _ZONE = "eas:Calendar:AllDayEvent", "eas:Calendar:Timezone"
#: The zone the Mac records beside every event it creates (PublicStrings-style named property).
_MAC_ZONE_KEY = allday.APPLE_ZONE_KEY


@dataclass(slots=True)
class Options:
    apply: bool = False
    folders: list[int] | None = None
    limit: int = DEFAULT_LIMIT
    batch_size: int = DEFAULT_BATCH_SIZE


@dataclass(slots=True)
class Plan:
    """What one item's repair writes (``changes``: key -> value, None removes)."""

    item_id: int
    mid: int
    change_number: int
    label: str
    changes: dict[str, str | None]
    note: str


@dataclass(slots=True)
class Totals:
    scanned: int = 0
    already_dates: int = 0
    planned: list[Plan] = field(default_factory=list)
    changed: int = 0
    left_alone: list[str] = field(default_factory=list)
    errors: int = 0
    conflicts: int = 0
    counts: Counter[str] = field(default_factory=Counter)


def _year(compact: str) -> int:
    return int(compact[:4]) if compact[:4].isdigit() else datetime.now().year


def _hint_zone(properties: dict[str, str | None], start: str) -> CalendarZone | None:
    """The zone the Mac recorded for the event (an IANA key), when it resolves to a real zone."""
    key = (properties.get(_MAC_ZONE_KEY) or "").strip()
    zone = zone_for_name(key, _year(start)) if key else None
    return zone if zone is not None and not zone.rules.is_utc else None


def _rekeyed(
    raw: str | None, delta: timedelta, zone: CalendarZone | None
) -> tuple[str | None, str | None]:
    """The stored exceptions with every key moved by ``delta`` and every edited time a date, or
    ``(None, why)`` when one cannot be moved."""
    if not raw:
        return raw, None
    try:
        loaded = json.loads(raw)
    except ValueError:
        return None, "its exceptions are not readable"
    if not isinstance(loaded, dict):
        return None, "its exceptions are not readable"
    moved: dict[str, object] = {}
    for key, entry in loaded.items():
        instant = parse_instant(canonical_instance_id(key))
        if instant is None:
            return None, f"an exception key is no instant ({key[:24]!r})"
        new_key = (instant + delta).strftime("%Y%m%dT%H%M%SZ")
        if isinstance(entry, dict):
            entry = dict(entry)
            for tag in ("StartTime", "EndTime"):
                value = entry.get(tag)
                if isinstance(value, str) and value and not allday.is_floating(value):
                    day = allday.day_of_instant(value, zone)
                    if day is not None:
                        entry[tag] = allday.floating_of(day)
        moved[new_key] = entry
    return json.dumps(moved), None


def plan_item(
    item_id: int,
    mid: int,
    change_number: int,
    subject: str,
    properties: dict[str, str | None],
    totals: Totals,
) -> Plan | None:
    """The repair of one stored appointment, or None (nothing to do, or left alone and noted)."""
    if properties.get(_ALL_DAY) != "1":
        return None
    start, end = properties.get(_START) or "", properties.get(_END) or ""
    if not start:
        return None
    totals.scanned += 1
    if allday.is_floating(start) and (not end or allday.is_floating(end)):
        totals.already_dates += 1
        return None
    blob = properties.get(_ZONE)
    stored = zone_from_blob(blob) if blob else None
    hint = _hint_zone(properties, start) if stored is None else None
    zone = stored or hint
    first, last = allday.floating_span(start, end, zone)
    changes: dict[str, str | None] = {_START: first, _END: last}
    note = f"{start}..{end or '-'} -> {first}..{last}"
    if hint is not None:
        changes[_ZONE] = hint.blob
        note += f" (zone {hint.name or properties.get(_MAC_ZONE_KEY)} from the Mac's own record)"
    if properties.get(RECURRENCE_KEY):
        old, new = parse_instant(start), parse_instant(first)
        if old is None or new is None:
            totals.left_alone.append(f"{subject[:40]!r}: its start is not an instant")
            return None
        moved, why = _rekeyed(properties.get(EXCEPTIONS_KEY), new - old, zone)
        if why is not None:
            totals.left_alone.append(f"{subject[:40]!r}: {why}")
            return None
        if properties.get(EXCEPTIONS_KEY):
            changes[EXCEPTIONS_KEY] = moved
        note += " (series: occurrence keys moved with it)"
    label = subject[:40]
    return Plan(item_id, mid, change_number, label, changes, note)


def _properties(item: Item) -> dict[str, str | None]:
    return {p.prop_key: p.value_text for p in item.properties}


def _read_batch(
    session: Session, mailbox_id: int, options: Options, after_id: int, totals: Totals
) -> tuple[list[Plan], int | None, int]:
    """Plans for the next batch of appointments: ``(plans, last item id read or None, read)``."""
    query = (
        select(Item)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.message_class == "IPM.Appointment",
            Item.is_associated.is_(False),
            Item.id > after_id,
        )
        .order_by(Item.id)
        .limit(options.batch_size)
    )
    if options.folders is not None:
        query = query.where(Item.folder_id.in_(options.folders))
    items = session.scalars(query).all()
    plans: list[Plan] = []
    for item in items:
        plan = plan_item(
            item.id, item.mid, item.change_number, item.subject or "", _properties(item), totals
        )
        if plan is not None:
            plans.append(plan)
    return plans, (items[-1].id if items else None), len(items)


def _apply(session: Session, plan: Plan) -> bool:
    """Write one plan; False when the item changed (or went) since it was read."""
    item = session.get(Item, plan.item_id)
    if item is None or item.change_number != plan.change_number:
        return False
    apply_property_changes(item, plan.changes)
    touch_item(session, item)
    return True


def repair_mailbox(
    factory: sessionmaker[Session],
    mailbox_id: int,
    options: Options,
    *,
    report: Callable[[str], None] = lambda _line: None,
) -> Totals:
    """Plan (and, with ``options.apply``, write) the repair of one mailbox's all-day events."""
    totals = Totals()
    after = 0
    while True:
        with session_scope(factory) as session:
            plans, last, read = _read_batch(session, mailbox_id, options, after, totals)
        if last is None:
            break
        after = last
        for plan in plans:
            totals.planned.append(plan)
            report(f"  {plan.label}: {plan.note}")
        if options.apply and plans:
            with session_scope(factory) as session:
                for plan in plans:
                    if options.limit and totals.changed >= options.limit:
                        break
                    if _apply(session, plan):
                        totals.changed += 1
                    else:
                        totals.conflicts += 1
        if read < options.batch_size or (options.limit and totals.changed >= options.limit):
            break
    return totals


def summary_lines(totals: Totals, options: Options) -> list[str]:
    lines = [
        f"all-day events looked at: {totals.scanned}",
        f"  already dates (nothing to do): {totals.already_dates}",
        f"  {'repaired' if options.apply else 'would be repaired'}: "
        f"{totals.changed if options.apply else len(totals.planned)}",
    ]
    if totals.conflicts:
        lines.append(f"  changed while the run was reading them (run again): {totals.conflicts}")
    for reason in totals.left_alone:
        lines.append(f"  left alone, needs a look: {reason}")
    return lines


def folder_ids_for(folders: Sequence[Folder], wanted: Sequence[str]) -> list[int] | None:
    """The ids of the folders a ``--folder`` list names (a role or a display name), None for all;
    raises ``LookupError`` naming the first that matches nothing."""
    if not wanted:
        return None
    found: list[int] = []
    for name in wanted:
        key = name.strip().casefold()
        ids = [
            f.id
            for f in folders
            if (f.special_role or "").casefold() == key or (f.display_name or "").casefold() == key
        ]
        if not ids:
            raise LookupError(name)
        found.extend(ids)
    return found
