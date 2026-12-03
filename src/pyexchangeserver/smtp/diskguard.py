"""Refuse mail while the volume the database lives on is nearly full (``452 4.3.1``).

Every write of the process (the mailboxes, the blobs, the write-ahead log, the backups' stream, an
EAS or web save) fails once the volume is full, so a sender that fills it takes down far more than
the SMTP port: with 200 messages an hour of 32 MiB an address, an ordinary VPS disk is full in a
few hours. This is Postfix's ``queue_minfree``: below :attr:`~pyexchangeserver.config.Config.
smtp_min_free_mib` free, ``MAIL FROM`` and the end of ``DATA`` are answered ``452 4.3.1``
(insufficient system storage: a sender keeps the message and tries again), which leaves the rest
of the free space to the writes that are not mail. The default (512 MiB) is several largest
messages, each of which is stored more than once over (the MIME, its decoded parts). A database
that is not a file (a test's memory database) has no volume to look at.
"""

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from sqlalchemy.engine import make_url

from ..config import Config

log = logging.getLogger(__name__)

REFUSE_STORAGE = "452 4.3.1 Insufficient system storage, try again later"
#: Seconds a reading of the free space is trusted (a mail is not smaller than a call to statvfs,
#: but a flood is faster than a message a second).
CACHE_SECONDS = 2.0


class DiskGuard:
    """Whether the data volume has room for mail."""

    def __init__(
        self,
        path: Path | None,
        min_free_bytes: int,
        *,
        usage: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._path = path
        self._min = min_free_bytes
        self._usage = usage
        self._clock = clock
        self._checked_at = float("-inf")
        self._low = False

    @classmethod
    def from_config(cls, config: Config | None) -> DiskGuard | None:
        """The guard for ``config``, or ``None`` (off, or no database file)."""
        if config is None or config.smtp_min_free_mib <= 0:
            return None
        url = make_url(config.database_url)
        if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
            return None
        return cls(Path(url.database).resolve().parent, config.smtp_min_free_mib * 1024 * 1024)

    def refusal(self) -> str | None:
        """``452 4.3.1`` while the volume is low on space, else ``None``. A volume that cannot be
        read is taken to have room (a check that fails must not stop all mail)."""
        if self._path is None:
            return None
        now = self._clock()
        if now - self._checked_at >= CACHE_SECONDS:
            self._checked_at = now
            was_low = self._low
            try:
                self._low = self._usage(self._path) < self._min
            except OSError:
                self._low = False
            if self._low != was_low:
                log.warning(
                    "data volume %s: mail is now %s",
                    self._path,
                    "refused (452 4.3.1), free space is below the minimum"
                    if self._low
                    else "accepted again",
                )
        return REFUSE_STORAGE if self._low else None
