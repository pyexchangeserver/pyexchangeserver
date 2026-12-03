"""The stdlib's header parser is paid for per address header on the composing policies.

``DEFAULT_POLICY`` / ``SMTP_POLICY`` build everything the server composes (an EWS ``To`` from the
client's ``EmailAddress`` text, an EAS draft). Their registry has no per-message budget, and it let
the stdlib's parser read every damaged element of at most 512 characters for free: 2000 damaged
400-character elements assigned to one ``To`` took 24.5 s. Each address header now draws on an
allowance of its own (16 KB of element text), as a standalone ``read_addresses`` always did.
"""

from __future__ import annotations

from email.message import EmailMessage
from email.utils import formataddr
from typing import Any

import pytest

from pyexchangeserver.content import headerguard
from pyexchangeserver.content.headerguard import DEFAULT_POLICY, SMTP_POLICY

ALLOWANCE = 16 * 1024


class _Counted:
    """``headerguard._stdlib_pairs`` that counts the elements handed to the stdlib's parser (and
    the characters in them)."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.calls = 0
        self.chars = 0

    def __call__(self, text: str) -> Any:
        self.calls += 1
        self.chars += len(text)
        return self._real(text)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> _Counted:
    counter = _Counted(headerguard._stdlib_pairs)  # noqa: SLF001
    monkeypatch.setattr(headerguard, "_stdlib_pairs", counter)
    return counter


def _damaged(count: int, width: int = 400) -> str:
    """``count`` elements of runs of quotes: damaged, and the stdlib's parser's worst shape."""
    return ", ".join('"' * width + str(i) for i in range(count))


@pytest.mark.parametrize("policy", [DEFAULT_POLICY, SMTP_POLICY], ids=["default", "smtp"])
def test_thousands_of_damaged_elements_cost_the_stdlib_one_allowance(
    policy: Any, counted: _Counted
) -> None:
    message = EmailMessage(policy=policy)
    message["To"] = _damaged(2000)
    assert 0 < counted.chars <= ALLOWANCE
    assert counted.calls <= ALLOWANCE // 400


def test_the_allowance_is_per_header_not_per_process(counted: _Counted) -> None:
    """A second header gets its own allowance (a registry shared by every compose of the process
    must not run dry for the next one), and so does the same header of the next message."""
    for _ in range(2):
        message = EmailMessage(policy=DEFAULT_POLICY)
        message["To"] = _damaged(200)
        message["Cc"] = _damaged(200)
    assert 3 * ALLOWANCE < counted.chars <= 4 * ALLOWANCE


def test_hostile_addresses_through_formataddr_as_the_ews_compose_builds_them(
    counted: _Counted,
) -> None:
    value = ", ".join(formataddr(("", '"' * 300 + f"{i}@x.test")) for i in range(1000))
    message = EmailMessage(policy=DEFAULT_POLICY)
    message["To"] = value
    assert counted.chars <= ALLOWANCE


def test_an_ordinary_compose_with_a_few_damaged_elements_is_read_as_before(
    counted: _Counted,
) -> None:
    """Under the allowance the stdlib's parser still reads a damaged element -- that is main's
    reading -- so the recipient next to the damage is kept."""
    pad = ", ".join(f"u{i}@x.test" for i in range(58))
    assert len(pad) > headerguard.LINEAR_READ_CHARS
    message = EmailMessage(policy=DEFAULT_POLICY)
    message["To"] = f"{pad}, b@y.test[, c@z.test]"
    assert counted.calls == 2
    addresses = {a.addr_spec for a in message["To"].addresses}
    assert {"b@y.test", "c@z.test"} <= addresses and len(addresses) == 60


def test_a_parsed_message_still_draws_on_its_own_budget(counted: _Counted) -> None:
    """The budgeted registry of ``parse_bytes`` is unchanged: the damaged elements of all the
    headers of one message share its 32 KB (each header here is under the 32 KB a field is read
    to, so a second allowance would show as more than the budget)."""
    raw = (
        "From: s@x.test\r\nTo: " + _damaged(70) + "\r\nCc: " + _damaged(70) + "\r\n\r\nb"
    ).encode()
    message = headerguard.parse_bytes(raw)
    str(message["To"]), str(message["Cc"])  # (a header is read when it is first asked for)
    assert ALLOWANCE < counted.chars <= headerguard.STDLIB_READ_BUDGET
