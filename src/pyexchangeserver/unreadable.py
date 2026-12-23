"""One stored item whose data no reader foresaw, among many that are fine.

A device asks for a folder at a time, and anybody can mail an item into it. Where one answer carries
many items, an item that cannot be written must not keep the others from the device: it would ask
again for ever and never get anything new. Such an item is left out, or answered with its id or an
error of its own, and logged with its traceback: it is a bug to be found, not a state to live with.
"""

from __future__ import annotations

from typing import Final

#: What reading an item raises because of its DATA: a date past the calendar's end, a value of a
#: kind nobody expected, a nesting too deep. The errors of the database and of the blob store are
#: not the item's and are not among them: they fail the request, and the client sends it again.
UNREADABLE: Final = (
    ArithmeticError,
    AssertionError,
    AttributeError,
    LookupError,
    RecursionError,
    TypeError,
    ValueError,
)
