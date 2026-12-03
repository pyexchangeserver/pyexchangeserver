"""``strftime`` with a four-digit year on every platform.

``strftime("%Y")`` follows the C library: glibc writes year 1 as ``1`` and year 999 as ``999``,
Windows as ``0001`` and ``0999``. Every compact (``yyyyMMddTHHmmssZ``) or ``xs:dateTime`` the server
SERVES (EAS, EWS, iMIP) or uses as a key (an occurrence's InstanceId) is four-digit-year by
definition, so a value at the edge of the calendar must not come out ``1-01-01T00:00:00.000Z`` on
the Linux box and right on a Windows test run. :func:`strftime` fills the year in itself.
"""

from __future__ import annotations

from datetime import date


def strftime(moment: date, fmt: str) -> str:
    """``moment.strftime(fmt)`` with every ``%Y`` a zero-padded four-digit year.

    ``moment`` is a ``datetime`` or a ``date``. A literal ``%%Y`` is not supported (nothing here
    formats one).
    """
    return moment.strftime(fmt.replace("%Y", f"{moment.year:04d}"))
