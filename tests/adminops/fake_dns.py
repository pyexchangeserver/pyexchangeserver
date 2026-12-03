"""A fake DNS for the checker's tests: no network, answers from a table."""

from __future__ import annotations

import asyncio

from pyexchangeserver.adminops.dnscheck import Answer

AUTH_IP = "192.0.2.53"
PUBLIC_IPS = ("1.1.1.1", "8.8.8.8", "9.9.9.9")


class FakeResolver:
    """``zone`` answers every server; ``per_server`` overrides one server's answer.

    Unknown questions are NODATA. A value of ``None`` in either table means "time out".
    """

    def __init__(self) -> None:
        self.zone: dict[tuple[str, str], Answer | None] = {}
        self.per_server: dict[tuple[str, str, str], Answer | None] = {}
        self.calls: list[tuple[str, str, str, bool]] = []
        self.delay = 0.0
        self.active = 0
        self.max_active = 0

    def set(self, name: str, rtype: str, answer: Answer | None) -> None:
        self.zone[(name, rtype)] = answer

    def set_on(self, server: str, name: str, rtype: str, answer: Answer | None) -> None:
        self.per_server[(server, name, rtype)] = answer

    async def query(self, server: str, name: str, rdtype: str, *, recursion: bool) -> Answer:
        self.calls.append((server, name, rdtype, recursion))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            key = (server, name, rdtype)
            if key in self.per_server:
                found = self.per_server[key]
            else:
                found = self.zone.get((name, rdtype), Answer("nodata"))
            if found is None:
                return Answer("timeout")
            return found
        finally:
            self.active -= 1
