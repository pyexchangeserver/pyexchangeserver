"""Giving the memory of a large send back to the system once no large send is left.

A send holds a few copies of its message for a moment: the request, the reading, the rows it
stores. glibc serves a block over its mmap threshold with ``mmap`` and unmaps it when it is freed,
but that threshold starts at 128 KiB and moves up (to 32 MiB at most) each time such a block is
freed. After the first large message the next ones come from the heap, and a heap that grew for a
send keeps its free pages in the process: after one send of a 61.6 MiB message the server held 23
to 137 MiB more than before it (the measuring harness, run to run).

:func:`trim_free_memory` hands them back with glibc's ``malloc_trim(0)``, which releases the free
pages of every arena, not just the top of the heap. The sends do not call it: the large-send slots
(``smtp.submission``) schedule it for ``TRIM_DELAY`` (a second) after the last large message has
left its slot, to run in a thread of its own. Not at the moment the slot goes back, because the
request that gave it back still holds what it prepared (the wire message and the reading of it,
with the attachments decoded) and frees that when it returns: a trim made first left 45 MiB of it
in the heap in some runs. And not in the thread that gave the slot back, which may be an event
loop's, or hold the database's one write lock (a send prepared again inside its transaction,
because a fact it rested on changed, gives its slot back there). Setting ``MALLOC_MMAP_THRESHOLD_``
instead gave the memory back as well, but it made every block of 128 KiB or more a fresh
``mmap``: 15 % more CPU for a send and 40 to 75 % more time in its parses.
"""

from __future__ import annotations

import logging
import mmap
import sys
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

MiB = 1024 * 1024
#: Where Linux says how much of the process is resident (the second field, in pages).
STATM = "/proc/self/statm"


def _malloc_trim() -> Callable[[int], int] | None:
    """glibc's ``malloc_trim``, or ``None`` where there is none: macOS, Windows, musl, and every
    system that is not Linux with glibc. Looked up at each call: a few microseconds, against a
    trim that walks every arena.

    Where the platform is not Linux nothing is opened at all: on Windows a bare library name is
    searched for in the DLL path.
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        function = ctypes.CDLL("libc.so.6").malloc_trim
        function.argtypes = [ctypes.c_size_t]
        function.restype = ctypes.c_int
    except (ImportError, OSError, AttributeError):  # no ctypes, no libc.so.6 (musl), no symbol
        return None
    return function


def _resident_bytes() -> int | None:
    """The process's resident memory, or ``None`` where there is no ``/proc/self/statm``."""
    try:
        with open(STATM, "rb") as statm:
            return int(statm.read().split()[1]) * mmap.PAGESIZE
    except (OSError, ValueError, IndexError):
        return None


def trim_free_memory() -> None:
    """Hand the free memory of every allocator arena back to the system, now, in the calling
    thread (the keeper's timer thread, ``smtp.submission``), and log what it released at DEBUG.

    A no-op where there is no glibc, and it never raises: an error is logged at WARNING.
    """
    try:
        trim = _malloc_trim()
        if trim is None:
            return
        say = logger.isEnabledFor(logging.DEBUG)
        before = _resident_bytes() if say else None
        started = time.perf_counter()
        trim(0)
        took = (time.perf_counter() - started) * 1000
        if not say:
            return
        after = _resident_bytes()
        if before is None or after is None:
            logger.debug("trimmed the allocator in %.1f ms", took)
        else:
            logger.debug(
                "trimmed the allocator: resident %.1f -> %.1f MiB (%.1f MiB released) in %.1f ms",
                before / MiB,
                after / MiB,
                (before - after) / MiB,
                took,
            )
    except Exception:
        logger.warning("the allocator could not be trimmed", exc_info=True)
