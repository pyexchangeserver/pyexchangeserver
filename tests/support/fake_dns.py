"""A small authoritative DNS server for tests: a UDP socket on 127.0.0.1 in a thread.

It answers over a real socket with dnspython's ``dns.message`` API, so a test can point the server's
own resolver code at it (a name server, a port) and see what the code does with the answers a real
name server gives: a record, NXDOMAIN, SERVFAIL, REFUSED, no answer at all (a timeout), or no
answer for a while and then the record.

A name is looked up as TXT; ``rules`` maps a lower-case name (no trailing dot) to what it answers:

* ``"nxdomain"``, ``"servfail"``, ``"refused"``: that response code;
* ``"drop"``: nothing, for ever (the resolver times out);
* ``"empty"``: NOERROR with no record (the name exists, there is no TXT);
* ``bytes``: that TXT record;
* ``Flaky(record, hold)``: nothing until ``hold`` seconds after the FIRST query for the name, then
  the record (a lookup that timed out once and is answered the next time).

A name that is in no rule is NXDOMAIN. ``queries`` writes down every query: (monotonic time, name).
"""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass

import dns.flags
import dns.message
import dns.name
import dns.rcode
import dns.rdata
import dns.rdataclass
import dns.rdatatype
import dns.rrset


@dataclass(frozen=True)
class Flaky:
    """No answer for ``hold`` seconds after the first query of the name, the ``record`` after."""

    record: bytes
    hold: float


Rule = str | bytes | Flaky


class FakeDns:
    def __init__(self, rules: dict[str, Rule] | None = None) -> None:
        self.rules: dict[str, Rule] = dict(rules or {})
        self.queries: list[tuple[float, str]] = []
        self._first: dict[str, float] = {}
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.settimeout(0.1)
        self.port: int = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="fake-dns", daemon=True)

    def __enter__(self) -> FakeDns:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._sock.close()

    def count(self, name: str) -> int:
        """How many queries the server saw for ``name``."""
        with self._lock:
            return sum(1 for _when, queried in self.queries if queried == name.lower())

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, peer = self._sock.recvfrom(4096)
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                query = dns.message.from_wire(data)
            except Exception:  # noqa: BLE001 - not a query: no answer
                continue
            reply = self._answer(query)
            if reply is not None:
                self._sock.sendto(reply.to_wire(), peer)

    def _answer(self, query: dns.message.Message) -> dns.message.Message | None:
        question = query.question[0]
        name = question.name.to_text().rstrip(".").lower()
        now = time.monotonic()
        with self._lock:
            self.queries.append((now, name))
            first = self._first.setdefault(name, now)
        rule = self.rules.get(name, "nxdomain")
        response = dns.message.make_response(query)
        response.flags |= dns.flags.AA
        if isinstance(rule, Flaky):
            if now - first < rule.hold:
                return None
            rule = rule.record
        if rule == "drop":
            return None
        if rule == "nxdomain":
            response.set_rcode(dns.rcode.NXDOMAIN)
        elif rule == "servfail":
            response.set_rcode(dns.rcode.SERVFAIL)
        elif rule == "refused":
            response.set_rcode(dns.rcode.REFUSED)
        elif rule == "empty":
            pass
        elif isinstance(rule, bytes) and question.rdtype == dns.rdatatype.TXT:
            chunks = [rule[i : i + 255] for i in range(0, len(rule), 255)] or [b""]
            rdata = dns.rdata.from_text(
                dns.rdataclass.IN,
                dns.rdatatype.TXT,
                " ".join('"' + c.decode("ascii").replace('"', r"\"") + '"' for c in chunks),
            )
            response.answer.append(dns.rrset.from_rdata(question.name, 300, rdata))
        return response
