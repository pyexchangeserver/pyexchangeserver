"""A count-only probe of the stored mail: how many messages have a header block that the parser
and a mail client read differently, and which shapes.

``straighten_headers`` writes every header block of a message as the parser reads it, at every
door; the mail stored before keeps its lines, and the rows derived from it (the subject, the
recipients, the attachments) were read without them. This asks of each stored message whether
``straighten_headers(raw) is not raw`` and which shapes it would write
(:func:`~pyexchangeserver.content.mime.header_shapes`), and says **counts only**: how many
messages, how many with a shape, how many with each shape at the top of the message and in its
parts. The count decides whether ``reparse-mail`` should repair stored mail (it does not: this item
does not). Nothing of a message is printed or logged: no subject, address, id or size of one
message.

It never writes. Run it on a restored copy of the database (the rehearsal's), not on the live
one::

    uv run python -m pyexchangeserver.admin.header_shapes /path/to/the/copy.db

Messages are read one at a time through the loaded item (``item.mime_blob``), never by a query for
the column: a message of tens of MiB is in memory alone, and goes before the next is read.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..content.headerguard import DEFAULT_LIMITS, HeaderLimits
from ..content.mime import header_shapes
from ..store import Item, create_read_only_engine, create_read_session_factory

#: Items read for their ids at a time (the messages themselves are read one at a time).
BATCH = 500


@dataclass(slots=True)
class ShapeReport:
    """The counts a probe makes. ``messages`` have a stored message; ``with_shape`` are those that
    ``straighten_headers`` would change; ``by_shape`` counts the messages that have each shape
    (``top.<shape>``: in the header block of the message itself, ``nested.<shape>``: in any other)
    and ``occurrences`` the lines written for each; ``unreadable`` the messages the probe could not
    read (its error is counted, never its text)."""

    items: int = 0
    messages: int = 0
    with_shape: int = 0
    top_only: int = 0
    nested: int = 0
    unreadable: int = 0
    by_shape: Counter[str] = field(default_factory=Counter)
    occurrences: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, object]:
        return {
            "items": self.items,
            "messages": self.messages,
            "with_shape": self.with_shape,
            "with_shape_in_the_message_itself_only": self.top_only,
            "with_shape_in_a_part": self.nested,
            "unreadable": self.unreadable,
            "messages_by_shape": dict(sorted(self.by_shape.items())),
            "occurrences_by_shape": dict(sorted(self.occurrences.items())),
        }


def probe(
    factory: sessionmaker[Session],
    *,
    limits: HeaderLimits | None = None,
    batch: int = BATCH,
    limit: int | None = None,
) -> ShapeReport:
    """Count the shapes of the messages ``factory``'s database stores, one message at a time.

    ``limit``: stop after this many items (a rehearsal of the probe). Reads only: the sessions are
    the caller's to make read-only (:func:`main` does)."""
    report = ShapeReport()
    last = 0
    while limit is None or report.items < limit:
        with factory() as session:
            ids = list(
                session.scalars(
                    select(Item.id).where(Item.id > last).order_by(Item.id).limit(batch)
                )
            )
            for item_id in ids:
                if limit is not None and report.items >= limit:
                    return report
                last = item_id
                report.items += 1
                item = session.get(Item, item_id)
                if item is None:  # (gone since the ids were read)
                    continue
                try:
                    raw = item.mime_blob
                    if not raw:
                        continue
                    report.messages += 1
                    shapes = header_shapes(bytes(raw), limits or DEFAULT_LIMITS)
                except Exception:  # noqa: BLE001 - counted, whatever it was
                    report.unreadable += 1
                    continue
                finally:
                    session.expunge(item)  # (the message goes before the next is read)
                if not shapes:
                    continue
                report.with_shape += 1
                if any(name.startswith("nested.") for name in shapes):
                    report.nested += 1
                else:
                    report.top_only += 1
                report.by_shape.update(shapes.keys())
                report.occurrences.update(shapes)
        if not ids:
            break
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("database", help="path of a COPY of the database (opened read-only)")
    parser.add_argument("--limit", type=int, default=None, help="stop after this many items")
    parser.add_argument("--batch", type=int, default=BATCH, help="ids read at a time")
    args = parser.parse_args(argv)
    engine = create_read_only_engine(f"sqlite+pysqlite:///{args.database}")
    try:
        report = probe(create_read_session_factory(engine), batch=args.batch, limit=args.limit)
    finally:
        engine.dispose()
    json.dump(report.as_dict(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
