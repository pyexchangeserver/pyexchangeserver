"""The inbound authentication fails safe.

On 87d0a91 (live since 2026-10-30) a spoof of a domain with ``p=reject`` went to Junk, and the
same message with one line before its first header field that continues nothing (``b" x\\r\\n"``)
went to the INBOX, stamped ``dmarc=temperror``: dkimpy's ``rfc822_parse`` raises an
``IndexError`` there (``headers[-1]`` with no header yet), ``check_dkim`` caught only
``DKIMException``, and ``authenticate_inbound``'s catch-all answered every exception with the
Inbox. Any internet sender can do it on port 25.

The class is "the DMARC verdict is not reached, so the message is delivered to the Inbox", and
this file pins its fix, a message is never put in the Inbox because its verdict could not be
reached:

* ``check_dkim``: whatever fails while the message is READ for DKIM is ``dkim=permerror``, as
  dkimpy's own format errors are, and DMARC is judged with DKIM failed;
* ``authenticate_inbound``: Junk until DMARC has judged the message, whatever stops it (an
  exception in any stage, the budget spent, a DMARC policy that could not be read), and DMARC's
  disposition after that, whatever stops ARC or the stamping. The stamps are what they were. Junk
  is not a drop: legitimate mail that meets an internal error is still delivered, to Junk;
* DMARC "not judged" is also what ``evaluate_dmarc`` calls ``temperror`` (a policy that could
  not be read, a budget spent before the organizational lookup), and where such a message goes
  depends on who could have caused it. An ambiguous From has domains, and so name servers, that
  are the sender's to choose (one of its own that never answers was enough): any failure on any
  candidate is Junk. A single From domain is not the sender's to stall: a DNS timeout (a
  resolver outage) stays in the Inbox as before this fix, and any other exception, the input's own
  (a domain dnspython cannot take) or a bug, is Junk;
* the From stage does not turn an error into "this message has no From" (``_from_domains``
  swallowed the ``RecursionError`` of the stdlib's address parser on nested comments:
  ``dmarc=none``, the Inbox).

Stub resolvers only (``spf_resolver``, ``dkim_dnsfunc``, ``dmarc_resolver`` and ``arc_dnsfunc``
are always injected: ``None`` does real lookups) and a fake clock for the budget, so nothing here
waits and nothing leaves the machine. The tests that pass on 87d0a91 too are fences: they keep
the fix from over-correcting (an error after DMARC judged the message must not Junk it).
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import getaddresses
from types import SimpleNamespace
from typing import Any

import dkim
import dns.name
import dns.resolver
import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import (
    InboundHandler,
    SplitMessage,
    _from_domains,
    authenticate_inbound,
    check_dkim,
    evaluate_dmarc,
)
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    create_user,
    session_scope,
)

INBOX = SpecialFolder.INBOX
JUNK = SpecialFolder.JUNK

OWN = "mx.example.com"
PEER = "203.0.113.9"
VICTIM = "victim.example"

#: The first line of a header block that continues nothing: whitespace, with no field before it.
ORPHANS = {"space": b" x\r\n", "tab": b"\tx\r\n"}
FORMS = ("bytes", "split")
#: What ``check_dkim`` answers for a message it cannot read.
PERMERROR = ("permerror", None, "dkim=permerror")


@dataclass(frozen=True)
class Mail:
    """A message as the SMTP session presents it: the bytes, the envelope sender, what SPF says
    of that sender, and where DMARC puts it once it has judged it (policy ``reject``)."""

    raw: bytes
    mail_from: str
    spf: str
    judged: SpecialFolder


#: A forged From of a domain that publishes ``p=reject``: SPF fails, no signature.
SPOOF = Mail(
    raw=b"From: ceo@victim.example\r\nTo: bob@example.com\r\nSubject: wire money\r\n\r\nnow\r\n",
    mail_from="bob@attacker.example",
    spf="fail",
    judged=JUNK,
)
#: The real thing: sent by the domain's own server, SPF passes and aligns.
LEGIT = Mail(
    raw=b"From: alice@victim.example\r\nTo: bob@example.com\r\nSubject: lunch\r\n\r\nnoon?\r\n",
    mail_from="alice@victim.example",
    spf="pass",
    judged=INBOX,
)
SCENARIOS = {"spoof": SPOOF, "legitimate": LEGIT}


def _policy(policy: str | None) -> Callable[[str], str | None]:
    """A DMARC resolver: the victim publishes ``p=<policy>`` (nothing when None), nobody else."""

    def resolver(name: str) -> str | None:
        if policy is not None and name == f"_dmarc.{VICTIM}":
            return f"v=DMARC1; p={policy}"
        return None

    return resolver


def _must_not_be_called(*_args: object, **_kwargs: object) -> Any:
    raise AssertionError("this lookup should not have been made")


def _raising(error: Exception) -> Callable[..., Any]:
    def boom(*_args: object, **_kwargs: object) -> Any:
        raise error

    return boom


def _stubs(mail: Mail, policy: str | None = "reject") -> dict[str, Any]:
    """Everything ``authenticate_inbound`` reads from DNS, answered locally."""
    return {
        "spf_resolver": lambda i, s, h: (mail.spf, "stub"),
        "dkim_dnsfunc": lambda name, timeout=5: None,
        "dmarc_resolver": _policy(policy),
        "arc_dnsfunc": lambda name, timeout=5: None,
    }


def _authenticate(
    mail: Mail,
    *,
    form: str = "bytes",
    raw: bytes | None = None,
    policy: str | None = "reject",
    **overrides: Any,
) -> tuple[bytes, SpecialFolder]:
    """``authenticate_inbound`` over ``raw`` (the mail's, unless given) in each way it is given
    the message; the stamped message as bytes, and the disposition."""
    content = mail.raw if raw is None else raw
    kwargs: dict[str, Any] = {
        "peer_ip": PEER,
        "helo": "mail.example.org",
        "mail_from": mail.mail_from,
        "authserv_id": OWN,
        **_stubs(mail, policy),
        **overrides,
    }
    if form == "split":
        message = SplitMessage(content)
        stamped, disposition = authenticate_inbound(message, **kwargs)
        assert stamped is message
        return message.compose(), disposition
    stamped_bytes, disposition = authenticate_inbound(content, **kwargs)
    assert isinstance(stamped_bytes, bytes)
    return stamped_bytes, disposition


def _authres(stamped: bytes) -> str:
    """The ``Authentication-Results`` line we stamped (the first line of the message)."""
    first = stamped.split(b"\r\n", 1)[0].decode()
    assert first.startswith("Authentication-Results: "), first
    return first


# --------------------------------------------------------------------------- #
# 1. check_dkim: a message that cannot be read for DKIM is a permerror
# --------------------------------------------------------------------------- #


def test_dkimpy_raises_an_indexerror_on_a_first_line_that_continues_nothing() -> None:
    """The premise: dkimpy's own parser raises something that is not a ``DKIMException``."""
    for first in ORPHANS.values():
        with pytest.raises(IndexError):
            dkim.rfc822_parse(first + SPOOF.raw)


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("first", ORPHANS.values(), ids=ORPHANS)
def test_a_first_line_that_continues_nothing_is_a_dkim_permerror(first: bytes, form: str) -> None:
    content = first + SPOOF.raw
    given = content if form == "bytes" else SplitMessage(content)
    assert check_dkim(given, dnsfunc=_must_not_be_called) == PERMERROR


@pytest.mark.parametrize(
    "error",
    [IndexError("headers[-1]"), ValueError("x"), RuntimeError("x"), KeyError("x"), MemoryError()],
    ids=lambda error: type(error).__name__,
)
@pytest.mark.parametrize("reading", ["dkim_view", "PieceDKIM"])
def test_whatever_the_reading_of_the_message_raises_is_a_dkim_permerror(
    monkeypatch: pytest.MonkeyPatch, reading: str, error: Exception
) -> None:
    monkeypatch.setattr(inbound_module, reading, _raising(error))
    assert check_dkim(SPOOF.raw, dnsfunc=_must_not_be_called) == PERMERROR


def test_the_dkim_verdicts_that_were_not_faults_are_unchanged() -> None:
    """The fence: dkimpy's own format errors were a permerror before, no signature is ``none``,
    and a signature that cannot be checked is still judged where the key is looked up."""
    assert check_dkim(b"no colon here\r\n\r\nbody") == PERMERROR
    assert check_dkim(SPOOF.raw) == ("none", None, "dkim=none")
    signed = (
        b"DKIM-Signature: v=1; a=rsa-sha256; c=relaxed/relaxed; d=attacker.example; s=sel;\r\n"
        b"\th=from; bh=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=; b=AAAA\r\n"
    )
    result = check_dkim(signed + SPOOF.raw, dnsfunc=lambda name, timeout=5: None)
    assert result == ("fail", "attacker.example", "dkim=fail header.d=attacker.example")


# --------------------------------------------------------------------------- #
# 2. The fault itself: the spoof with an orphan first line, and its legitimate twin
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("policy", ["reject", "quarantine"])
@pytest.mark.parametrize("first", ORPHANS.values(), ids=ORPHANS)
def test_the_spoof_with_an_orphan_first_line_goes_to_junk(
    first: bytes, policy: str, form: str
) -> None:
    stamped, disposition = _authenticate(SPOOF, raw=first + SPOOF.raw, policy=policy, form=form)
    assert disposition == JUNK
    authres = _authres(stamped)
    assert "dkim=permerror" in authres  # DKIM failed ...
    assert f"dmarc=fail header.from={VICTIM} (p={policy})" in authres  # ... and DMARC judged it
    assert "dmarc=temperror" not in authres
    assert stamped.endswith(first + SPOOF.raw)  # the message is delivered, whole, to Junk


@pytest.mark.parametrize("policy", ["reject", "quarantine"])
def test_the_spoof_without_the_orphan_line_is_junk_as_it_always_was(policy: str) -> None:
    stamped, disposition = _authenticate(SPOOF, policy=policy)
    assert disposition == JUNK
    assert f"dmarc=fail header.from={VICTIM} (p={policy})" in _authres(stamped)


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("first", ORPHANS.values(), ids=ORPHANS)
def test_the_legitimate_message_with_an_orphan_first_line_reaches_the_inbox(
    first: bytes, form: str
) -> None:
    stamped, disposition = _authenticate(LEGIT, raw=first + LEGIT.raw, form=form)
    assert disposition == INBOX
    authres = _authres(stamped)
    assert "spf=pass" in authres
    assert "dkim=permerror" in authres
    assert f"dmarc=pass header.from={VICTIM} (p=reject)" in authres  # DMARC pass by SPF


# --------------------------------------------------------------------------- #
# 3. An exception before the verdict is Junk, one after it keeps DMARC's disposition
# --------------------------------------------------------------------------- #

#: The stages before the verdict, as ``authenticate_inbound`` calls them. (The DKIM check is one
#: no longer: a DKIM check that raises is ``dkim=permerror`` and DMARC is
#: judged all the same -- the next test. The From stage is ``_author_domains``,
#: which reads the From the way the server shows it; it was ``_from_domains``.)
STAGES = {
    "spf": "check_spf",
    "author domains": "_author_domains",
    "dmarc": "evaluate_dmarc",
}


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("stage", STAGES)
def test_an_exception_before_the_verdict_is_junk(
    monkeypatch: pytest.MonkeyPatch, stage: str, scenario: str, form: str
) -> None:
    mail = SCENARIOS[scenario]
    monkeypatch.setattr(inbound_module, STAGES[stage], _raising(RuntimeError(stage)))
    stamped, disposition = _authenticate(mail, form=form)
    # (a legitimate message too: Junk is not a drop, and the Inbox is not where a failure goes)
    assert disposition == JUNK
    # (and the stamp is the one it always was)
    assert _authres(stamped) == f"Authentication-Results: {OWN}; dmarc=temperror"
    assert stamped.endswith(mail.raw)


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_an_exception_in_the_dkim_check_is_a_permerror_and_dmarc_judges(
    monkeypatch: pytest.MonkeyPatch, scenario: str, form: str
) -> None:
    """Whatever the DKIM check raises is ``dkim=permerror`` (the handler in
    ``authenticate_inbound``, beside the one in ``check_dkim_signatures``), and the message goes on
    to DMARC: the spoof is Junk by its ``p=reject``, the legitimate message passes DMARC by SPF and
    reaches the Inbox. Neither is decided by the failure."""
    mail = SCENARIOS[scenario]
    monkeypatch.setattr(inbound_module, "check_dkim_signatures", _raising(RuntimeError("dkim")))
    stamped, disposition = _authenticate(mail, form=form)
    assert disposition == mail.judged
    authres = _authres(stamped)
    assert "dkim=permerror" in authres
    assert "dmarc=temperror" not in authres


#: A From the standard library's address parser cannot read: it is recursive, and a few hundred
#: nested comments (a few KB, far inside the 32 KB a header field may have) overflow its stack.
NESTED = "(" * 2000 + ")" * 2000


def _nested_from(address: str) -> bytes:
    return f"From: {NESTED} {address}\r\nTo: bob@example.com\r\nSubject: s\r\n\r\nnow\r\n".encode()


def test_the_address_parser_raises_on_nested_comments_and_from_domains_lets_it() -> None:
    """The premise, and the contract: an ERROR of reading the From is not "no From"."""
    with pytest.raises(RecursionError):
        getaddresses([f"{NESTED} ceo@victim.example"])
    for given in (_nested_from("ceo@victim.example"), SplitMessage(_nested_from("x@y.example"))):
        with pytest.raises(RecursionError):
            _from_domains(given)
    # (and what is no error stays what it was: nothing to read is an empty list)
    assert _from_domains(b"Subject: s\r\n\r\nbody") == []
    assert _from_domains(b"From: undisclosed-recipients:;\r\n\r\nbody") == []


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_from_that_cannot_be_read_is_junk_not_a_message_without_one(
    scenario: str, form: str
) -> None:
    """The From stage's own failure, not an injected one. It used to be swallowed there as "this
    message has no From": ``dmarc=none`` and the Inbox, for a spoof of ``p=reject`` that any client
    shows as ``ceo@victim.example``."""
    mail = SCENARIOS[scenario]
    address = "ceo@victim.example" if scenario == "spoof" else "alice@victim.example"
    raw = _nested_from(address)
    stamped, disposition = _authenticate(mail, raw=raw, form=form)
    assert disposition == JUNK
    assert _authres(stamped) == f"Authentication-Results: {OWN}; dmarc=temperror"
    assert stamped.endswith(raw)


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("error", [IndexError("headers[-1]"), ValueError("x"), MemoryError()])
def test_an_exception_while_dkim_reads_the_message_is_judged_with_dkim_failed(
    monkeypatch: pytest.MonkeyPatch, scenario: str, error: Exception
) -> None:
    """Not the catch-all: DKIM failed, DMARC still judges (so the legitimate one is not Junked)."""
    mail = SCENARIOS[scenario]
    monkeypatch.setattr(inbound_module, "dkim_view", _raising(error))
    stamped, disposition = _authenticate(mail)
    assert disposition == mail.judged
    authres = _authres(stamped)
    assert "dkim=permerror" in authres
    assert f"header.from={VICTIM} (p=reject)" in authres


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_resolver_that_fails_for_spf_is_a_temperror_and_dmarc_still_judges(
    scenario: str, form: str
) -> None:
    """The fence: ``check_spf`` already turned a resolver error into ``spf=temperror`` (it is not
    the catch-all), and DMARC judges with SPF failed: ``p=reject`` is Junk, ``p=none`` the Inbox."""
    mail = SCENARIOS[scenario]
    overrides: dict[str, Any] = {"spf_resolver": _raising(TimeoutError("spf"))}
    stamped, disposition = _authenticate(mail, form=form, **overrides)
    assert disposition == JUNK
    assert "spf=temperror" in _authres(stamped)
    assert _authenticate(mail, form=form, policy="none", **overrides)[1] == INBOX


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_an_exception_in_arc_keeps_the_disposition_dmarc_decided(
    monkeypatch: pytest.MonkeyPatch, scenario: str, form: str
) -> None:
    """ARC can only raise a disposition: an ARC stage that fails leaves DMARC's, the Inbox for a
    message DMARC passed (it must not be Junked for an error after the verdict) and Junk for one
    it failed (it must not be Inboxed for one)."""
    mail = SCENARIOS[scenario]
    monkeypatch.setattr(inbound_module, "check_arc", _raising(RuntimeError("arc")))
    stamped, disposition = _authenticate(mail, form=form)
    assert disposition == mail.judged
    assert _authres(stamped) == f"Authentication-Results: {OWN}; dmarc=temperror"


# --------------------------------------------------------------------------- #
# 4. A DMARC that could not read the policy: Junk when a sender could have caused it
# --------------------------------------------------------------------------- #
#
# An ambiguous From (the domains, and so their name servers, are the sender's to choose): any
# failure to read any candidate is ``temperror`` and Junk. A single From domain: a DNS timeout is
# ``temperror`` and the Inbox, as before this fix (nobody gains by it: a resolver outage must not
# Junk everything), and any other exception is ``temperror`` and Junk (the input's own, or a bug).

#: What a lookup that times out raises, in its spellings: dnspython's, the builtin one (the
#: budget's, and what this repository's tests have always injected), and the one of a lookup that
#: no server answered. Built when used: an
#: exception raised twice collects the tracebacks of both.
TIMEOUTS: dict[str, Callable[[], Exception]] = {
    "dnspython": dns.resolver.LifetimeTimeout,
    "builtin": lambda: TimeoutError("dns"),
    # SERVFAIL (or REFUSED) from every server: a lookup nobody answered, a timeout's twin
    "unanswered": dns.resolver.NoNameservers,
}
#: Failures that are no timeout: the input's (a From domain dnspython cannot take) and a bug.
OTHER_FAILURES: dict[str, Callable[[], Exception]] = {
    "label too long": lambda: dns.name.LabelTooLong("label"),
    "empty label": lambda: dns.name.EmptyLabel("label"),
    "ValueError": lambda: ValueError("a domain string"),
    "RuntimeError": lambda: RuntimeError("a bug"),
}
FAILURES = {**TIMEOUTS, **OTHER_FAILURES}


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("timeout", TIMEOUTS)
def test_a_dns_timeout_on_the_one_from_domain_is_a_temperror_in_the_inbox(
    timeout: str, scenario: str, form: str
) -> None:
    """Nobody has a hand in it (our resolver, the network): as before this fix, the message is not
    Junked for the length of an outage. A spoof is of somebody else's domain, and its name
    servers are not the sender's to stall."""
    mail = SCENARIOS[scenario]
    resolver = _raising(TIMEOUTS[timeout]())
    stamped, disposition = _authenticate(mail, form=form, dmarc_resolver=resolver)
    assert disposition == INBOX
    assert _authres(stamped).endswith(f"dmarc=temperror header.from={VICTIM}; arc=none")


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("failure", OTHER_FAILURES)
def test_any_other_failure_on_the_one_from_domain_is_a_temperror_in_junk(
    failure: str, scenario: str, form: str
) -> None:
    """Raised by the input (a From domain dnspython cannot take) or a bug: no DNS blip."""
    mail = SCENARIOS[scenario]
    resolver = _raising(OTHER_FAILURES[failure]())
    stamped, disposition = _authenticate(mail, form=form, dmarc_resolver=resolver)
    assert disposition == JUNK
    assert _authres(stamped).endswith(f"dmarc=temperror header.from={VICTIM}; arc=none")


def _no_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Refuse the sockets a lookup sends on, and write each attempt down: the code under test takes
    a refusal for a failed lookup, so what a test asserts on is the list. (``send`` stays: the
    event loop's own socket pair writes with it.)"""
    attempts: list[str] = []

    def refuse(*_args: object, **_kwargs: object) -> None:
        attempts.append("socket")
        raise AssertionError("network access")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "sendto", refuse)
    return attempts


#: From domains a sender can write at will and that dnspython's name handling refuses.
UNNAMEABLE = {
    "a label of 64 characters": f"ceo@{'a' * 64}.victim.example",
    "an empty label": "ceo@a..victim.example",
}


@pytest.mark.parametrize("domain", UNNAMEABLE.values(), ids=UNNAMEABLE)
def test_a_from_domain_dnspython_cannot_take_is_junk_with_the_real_resolver(
    monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    """The production resolver, on an input failure that is no timeout. The name is refused before
    any packet is sent, the organizational record (``p=reject`` at ``victim.example``) is never
    read, and this used to be the Inbox. It is refused earlier still: a
    From domain that is no domain name (an empty label, a label of 64 characters) is a
    ``dmarc=permerror`` in Junk before any resolver is asked (the stamp was ``dmarc=temperror``,
    the resolver's refusal)."""
    attempts = _no_network(monkeypatch)
    raw = f"From: {domain}\r\nTo: bob@example.com\r\nSubject: s\r\n\r\nnow\r\n".encode()
    stamped, disposition = _authenticate(
        SPOOF, raw=raw, dmarc_resolver=inbound_module._default_dmarc_resolver
    )
    assert attempts == []
    assert disposition == JUNK
    assert 'dmarc=permerror reason="From domain is not a valid domain name"' in _authres(stamped)


def _silent_for_the_attacker(error: Exception) -> Callable[[str], str | None]:
    """The victim's name server answers; the sender's own (the other From domain) fails."""

    def resolver(name: str) -> str | None:
        if name == f"_dmarc.{VICTIM}":
            return "v=DMARC1; p=reject"
        raise error

    return resolver


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("order", ["victim first", "attacker first"])
@pytest.mark.parametrize("timeout", TIMEOUTS)
def test_an_ambiguous_from_whose_extra_domain_never_answers_is_junk(
    timeout: str, order: str, form: str
) -> None:
    """The second way into the Inbox: ``From: ceo@victim.example, x@attacker.example``, the second
    domain's name server silent. The lookup of that candidate raised, the whole evaluation was
    ``temperror`` and the answer the Inbox, with no malformed byte in the message. A timeout here
    is the sender's doing, unlike the one of the single From domain."""
    addresses = ["ceo@victim.example", "x@attacker.example"]
    if order == "attacker first":
        addresses.reverse()
    raw = f"From: {', '.join(addresses)}\r\nTo: bob@example.com\r\nSubject: s\r\n\r\nnow\r\n"
    resolver = _silent_for_the_attacker(TIMEOUTS[timeout]())
    stamped, disposition = _authenticate(
        SPOOF, raw=raw.encode(), form=form, dmarc_resolver=resolver
    )
    assert disposition == JUNK
    assert "dmarc=temperror" in _authres(stamped)


@pytest.mark.parametrize("timeout", TIMEOUTS)
def test_evaluate_dmarc_keeps_a_timeout_on_the_one_from_domain_in_the_inbox(timeout: str) -> None:
    result, method, disposition = evaluate_dmarc(
        f"news.{VICTIM}",
        "fail",
        "x.invalid",
        "fail",
        None,
        resolver=_raising(TIMEOUTS[timeout]()),
    )
    assert (result, disposition) == ("temperror", INBOX)
    assert method == f"dmarc=temperror header.from=news.{VICTIM}"


@pytest.mark.parametrize("failure", OTHER_FAILURES)
def test_evaluate_dmarc_junks_any_other_failure_on_the_one_from_domain(failure: str) -> None:
    result, method, disposition = evaluate_dmarc(
        f"news.{VICTIM}",
        "fail",
        "x.invalid",
        "fail",
        None,
        resolver=_raising(OTHER_FAILURES[failure]()),
    )
    assert (result, disposition) == ("temperror", JUNK)
    assert method == f"dmarc=temperror header.from=news.{VICTIM}"


@pytest.mark.parametrize("failure", FAILURES)
def test_evaluate_dmarc_junks_any_failure_to_read_a_candidate_of_an_ambiguous_from(
    failure: str,
) -> None:
    result, method, disposition = evaluate_dmarc(
        VICTIM,
        "fail",
        "x.invalid",
        "fail",
        None,
        resolver=_silent_for_the_attacker(FAILURES[failure]()),
        extra_from_domains=("attacker.example",),
    )
    assert (result, disposition) == ("temperror", JUNK)
    assert method == f"dmarc=temperror header.from={VICTIM}"


def test_a_budget_spent_before_the_organizational_lookup_is_a_temperror_in_the_inbox() -> None:
    """A single From domain: the policy that would have decided the message is unknown, not absent
    (it was ``none``, for a domain whose organizational record is ``p=reject``). The budget is no
    DNS blip either, but it is nothing a sender spends on a name server that is not its own."""
    queried: list[str] = []

    def resolver(name: str) -> str | None:
        queried.append(name)
        return "v=DMARC1; p=reject" if name == f"_dmarc.{VICTIM}" else None

    spent = time.monotonic() - 1
    result, method, disposition = evaluate_dmarc(
        f"news.{VICTIM}", "fail", "x.invalid", "fail", None, resolver=resolver, deadline=spent
    )
    assert queried == [f"_dmarc.news.{VICTIM}"]  # (the lookup that would have found p=reject)
    assert (result, disposition) == ("temperror", INBOX)
    assert method == f"dmarc=temperror header.from=news.{VICTIM}"


def test_a_budget_spent_before_an_organizational_lookup_of_an_ambiguous_from_is_junk() -> None:
    """The sender spends it on candidate domains of its own: nothing is read of the victim's."""
    result, method, disposition = evaluate_dmarc(
        f"news.{VICTIM}",
        "fail",
        "x.invalid",
        "fail",
        None,
        resolver=_policy("reject"),
        extra_from_domains=("other.example",),
        deadline=time.monotonic() - 1,
    )
    assert (result, disposition) == ("temperror", JUNK)
    assert method == f"dmarc=temperror header.from=news.{VICTIM}"


@pytest.mark.parametrize("deadline", [time.monotonic() - 1, None], ids=["spent", "none"])
def test_a_record_the_domains_own_lookup_found_is_judged_whatever_the_budget(
    deadline: float | None,
) -> None:
    """The fence: the budget gates the organizational lookup only, a record found at the
    domain's own name stands (and ``deadline=None`` gates nothing)."""
    own = {f"_dmarc.news.{VICTIM}": "v=DMARC1; p=reject"}
    result, _method, disposition = evaluate_dmarc(
        f"news.{VICTIM}",
        "fail",
        "x.invalid",
        "fail",
        None,
        resolver=lambda name: own.get(name),
        deadline=deadline,
    )
    assert (result, disposition) == ("fail", JUNK)


@pytest.mark.parametrize("ahead", [60.0, None], ids=["budget left", "no budget"])
def test_the_organizational_lookup_is_made_while_the_budget_lasts(ahead: float | None) -> None:
    result, method, disposition = evaluate_dmarc(
        f"news.{VICTIM}",
        "fail",
        "x.invalid",
        "fail",
        None,
        resolver=_policy("reject"),  # (the victim's organizational name only)
        deadline=None if ahead is None else time.monotonic() + ahead,
    )
    assert (result, disposition) == ("fail", JUNK)
    assert method == f"dmarc=fail header.from=news.{VICTIM} (p=reject)"


# --------------------------------------------------------------------------- #
# 5. The budget: spent before the verdict is Junk, spent in ARC is DMARC's verdict
# --------------------------------------------------------------------------- #


class Clock:
    """The ``time`` of ``smtp.inbound``: ``monotonic`` moves only when a stub says time passed."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def pass_time(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(inbound_module, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


#: The DKIM signature of a sender's own domain: it makes the DKIM stage look its key up.
SIGNATURE = (
    b"DKIM-Signature: v=1; a=rsa-sha256; c=relaxed/relaxed; d=attacker.example; s=sel;\r\n"
    b"\th=from; bh=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=; b=AAAA\r\n"
)


def _slow(clock: Clock, seconds: float, answer: Any) -> Callable[..., Any]:
    """A lookup that takes ``seconds`` (of the fake clock) and answers ``answer``."""

    def lookup(*_args: object, **_kwargs: object) -> Any:
        clock.pass_time(seconds)
        return answer

    return lookup


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_the_budget_spent_in_spf_is_junk(clock: Clock, scenario: str, form: str) -> None:
    mail = SCENARIOS[scenario]
    stamped, disposition = _authenticate(
        mail,
        form=form,
        spf_resolver=_slow(clock, inbound_module.AUTH_TOTAL_DEADLINE, (mail.spf, "slow")),
        dkim_dnsfunc=_must_not_be_called,
        dmarc_resolver=_must_not_be_called,
        arc_dnsfunc=_must_not_be_called,
    )
    assert disposition == JUNK
    authres = _authres(stamped)  # the stamps as they were: every skipped stage is a temperror
    assert f"spf={mail.spf}" in authres and "dkim=temperror" in authres
    assert f"dmarc=temperror header.from={VICTIM}" in authres and "arc=temperror" in authres


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_the_budget_spent_in_the_dkim_key_lookup_is_junk(clock: Clock, scenario: str) -> None:
    mail = SCENARIOS[scenario]
    key_lookups: list[bytes] = []

    def slow_key(name: bytes, timeout: float = 5) -> None:
        key_lookups.append(name)
        clock.pass_time(inbound_module.AUTH_TOTAL_DEADLINE)

    stamped, disposition = _authenticate(
        mail,
        raw=SIGNATURE + mail.raw,
        dkim_dnsfunc=slow_key,
        dmarc_resolver=_must_not_be_called,
        arc_dnsfunc=_must_not_be_called,
    )
    assert key_lookups == [b"sel._domainkey.attacker.example."]
    assert disposition == JUNK
    assert f"dmarc=temperror header.from={VICTIM}" in _authres(stamped)


#: The longest a name server that never answers holds one lookup of the real default resolvers
#: (measured against a silent loopback server: 5.41 s for SPF, for a DKIM key and for a DMARC
#: record alike; ``DNS_LOOKUP_TIMEOUT`` is 5 s) and the longest it can take to answer one.
SILENT = 5.4
SLOW_ANSWER = 5.0


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_slow_spf_and_a_slow_dkim_alone_do_not_spend_the_budget(
    clock: Clock, scenario: str, form: str
) -> None:
    """The fence, with the figures of the real resolvers: a sender's own name servers can hold
    SPF for 5.4 s and the DKIM key for 5.4 s, 10.8 s of the 20 s. DMARC is still asked and judges,
    so the legitimate message is not Junked and the spoof is Junked for its policy."""
    mail = SCENARIOS[scenario]
    stamped, disposition = _authenticate(
        mail,
        form=form,
        raw=SIGNATURE + mail.raw,
        spf_resolver=_slow(clock, SILENT, (mail.spf, "slow")),
        dkim_dnsfunc=_slow(clock, SILENT, None),
        arc_dnsfunc=_must_not_be_called,
    )
    assert disposition == mail.judged
    assert "dmarc=temperror" not in _authres(stamped)


def test_the_budget_spent_by_a_sender_with_slow_domains_of_its_own_is_junk(clock: Clock) -> None:
    """Slow ANSWERS, not silence: SPF and the DKIM key at 5.4 s each, then a From with two
    domains of the sender's own, each answering "no policy" just inside the lookup timeout (5 s).
    The 20 s budget is spent (20.8 s) when the last candidate, the victim's subdomain, is looked
    at. Its own name has no record and the organizational lookup, which would find ``p=reject``,
    used to be skipped for want of budget: "the policy could not be read" became "the domain
    publishes none", ``dmarc=fail (p=none)``, the Inbox."""
    asked: list[str] = []

    def resolver(name: str) -> str | None:
        asked.append(name)
        if "attacker" in name:
            clock.pass_time(SLOW_ANSWER)
            return None
        return "v=DMARC1; p=reject" if name == f"_dmarc.{VICTIM}" else None

    raw = (
        b"From: a@attacker1.example, b@attacker2.example, ceo@news.victim.example\r\n"
        b"To: bob@example.com\r\nSubject: s\r\n\r\nnow\r\n"
    )
    stamped, disposition = _authenticate(
        SPOOF,
        raw=SIGNATURE + raw,
        spf_resolver=_slow(clock, SILENT, ("fail", "slow")),
        dkim_dnsfunc=_slow(clock, SILENT, None),
        dmarc_resolver=resolver,
    )
    assert asked == [
        "_dmarc.attacker1.example",
        "_dmarc.attacker2.example",
        f"_dmarc.news.{VICTIM}",  # (and not the organizational name, where the policy is)
    ]
    assert disposition == JUNK
    authres = _authres(stamped)
    assert "dmarc=temperror" in authres and "(p=none)" not in authres


@pytest.mark.parametrize("form", FORMS)
def test_the_budget_spent_by_a_slow_resolver_on_the_one_from_domain_stays_in_the_inbox(
    clock: Clock, form: str
) -> None:
    """A single From domain, whose own name has no record, and the whole budget spent on that
    lookup: the organizational lookup, where the policy is, is not made (``temperror``). Nobody
    but our resolver spent it, so the message stays in the Inbox as it did; ARC is skipped, as
    the budget is gone."""
    asked: list[str] = []

    def slow_resolver(name: str) -> str | None:
        asked.append(name)
        clock.pass_time(inbound_module.AUTH_TOTAL_DEADLINE)
        return None

    raw = b"From: ceo@news.victim.example\r\nTo: bob@example.com\r\nSubject: s\r\n\r\nnow\r\n"
    stamped, disposition = _authenticate(
        SPOOF, raw=raw, form=form, dmarc_resolver=slow_resolver, arc_dnsfunc=_must_not_be_called
    )
    assert asked == [f"_dmarc.news.{VICTIM}"]
    assert disposition == INBOX
    authres = _authres(stamped)
    assert f"dmarc=temperror header.from=news.{VICTIM}" in authres and "arc=temperror" in authres


def _slow_policy(clock: Clock, seconds: float, policy: str) -> Callable[[str], str | None]:
    """The victim's DMARC resolver, taking ``seconds`` (of the fake clock) to answer."""
    answer = _policy(policy)

    def resolver(name: str) -> str | None:
        clock.pass_time(seconds)
        return answer(name)

    return resolver


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_the_budget_spent_after_dmarc_judged_leaves_dmarcs_disposition(
    clock: Clock, scenario: str, form: str
) -> None:
    """DMARC's own lookup used the last of the budget: ARC is not run (``arc=temperror``) and the
    disposition is the one DMARC decided."""
    mail = SCENARIOS[scenario]
    stamped, disposition = _authenticate(
        mail,
        form=form,
        dmarc_resolver=_slow_policy(clock, inbound_module.AUTH_TOTAL_DEADLINE, "reject"),
        arc_dnsfunc=_must_not_be_called,
        arc_trusted_sealers=frozenset({"relay.example"}),
    )
    assert disposition == mail.judged
    authres = _authres(stamped)
    assert "arc=temperror" in authres and "dmarc=temperror" not in authres


#: Two bogus-but-well-formed ARC sets: ``check_arc`` looks their keys up, one lookup per call.
ARC_SETS = b"".join(
    (
        f"ARC-Seal: i={i}; a=rsa-sha256; b=QQ==; cv={'none' if i == 1 else 'pass'}; "
        f"d=relay.example; s=sel\r\n"
        f"ARC-Message-Signature: i={i}; a=rsa-sha256; b=QQ==; bh=QQ==; d=relay.example; "
        f"h=from:subject; s=sel\r\n"
        f"ARC-Authentication-Results: i={i}; mx.example.com; dmarc=pass\r\n"
    ).encode()
    for i in (1, 2)
)


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_the_budget_spent_in_arc_leaves_dmarcs_disposition(
    clock: Clock, scenario: str, form: str
) -> None:
    mail = SCENARIOS[scenario]
    calls: list[bytes] = []

    def slow_arc(name: bytes, timeout: float = 5) -> None:
        calls.append(name)
        clock.pass_time(inbound_module.AUTH_TOTAL_DEADLINE)

    stamped, disposition = _authenticate(
        mail,
        form=form,
        raw=ARC_SETS + mail.raw,
        arc_dnsfunc=slow_arc,
        arc_trusted_sealers=frozenset({"relay.example"}),
    )
    assert len(calls) == 1  # (every call after the budget was spent was refused)
    assert disposition == mail.judged
    authres = _authres(stamped)
    assert "arc=temperror" in authres and "dmarc=temperror" not in authres


# --------------------------------------------------------------------------- #
# 6. A stamp that fails keeps the disposition decided so far
# --------------------------------------------------------------------------- #


def _failing_stamp(monkeypatch: pytest.MonkeyPatch, *, times: int | None) -> list[list[str]]:
    """``stamp_inbound`` fails its first ``times`` calls (every call when None); the methods it
    was asked to stamp, call by call."""
    calls: list[list[str]] = []
    real = inbound_module.stamp_inbound

    def stamp(content: bytes, **kwargs: Any) -> bytes:
        calls.append(kwargs["methods"])
        if times is None or len(calls) <= times:
            raise RuntimeError("stamp blew up")
        return real(content, **kwargs)

    monkeypatch.setattr(inbound_module, "stamp_inbound", stamp)
    return calls


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_stamp_that_fails_once_keeps_dmarcs_disposition(
    monkeypatch: pytest.MonkeyPatch, scenario: str, form: str
) -> None:
    mail = SCENARIOS[scenario]
    calls = _failing_stamp(monkeypatch, times=1)
    stamped, disposition = _authenticate(mail, form=form)
    assert disposition == mail.judged
    assert calls[1] == ["dmarc=temperror"]  # (the fallback stamp, as ever)
    assert _authres(stamped) == f"Authentication-Results: {OWN}; dmarc=temperror"


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_stamp_that_always_fails_keeps_dmarcs_disposition(
    monkeypatch: pytest.MonkeyPatch, scenario: str, form: str
) -> None:
    mail = SCENARIOS[scenario]
    _failing_stamp(monkeypatch, times=None)
    stamped, disposition = _authenticate(mail, form=form)
    assert disposition == mail.judged
    assert stamped == mail.raw  # the message as it came: delivered, unstamped


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_stamp_that_fails_when_dmarc_never_judged_is_junk(
    monkeypatch: pytest.MonkeyPatch, scenario: str, form: str
) -> None:
    """Both at once: a stage that broke before the verdict, and the stamp of that fails too. (The
    SPF check: a DKIM check that raises is a permerror, and DMARC judges.)"""
    mail = SCENARIOS[scenario]
    monkeypatch.setattr(inbound_module, "check_spf", _raising(RuntimeError("spf")))
    _failing_stamp(monkeypatch, times=None)
    stamped, disposition = _authenticate(mail, form=form)
    assert disposition == JUNK
    assert stamped == mail.raw  # (delivered unstamped, to Junk)


# --------------------------------------------------------------------------- #
# 7. Port 25 with INBOUND_AUTH on: the whole way through _deliver
# --------------------------------------------------------------------------- #


def _dns_of_the_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    spf: str,
    dmarc: Callable[[str], str | None] | None = None,
    real_dmarc: bool = False,
) -> None:
    """The module-level defaults ``_deliver`` falls back to (it injects none), answered locally.
    ``real_dmarc`` leaves the production DMARC resolver in place (for an input it refuses before
    it sends anything: the test blocks the sockets)."""
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: (spf, "stub"))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    if not real_dmarc:
        monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", dmarc or _policy("reject"))


def _folder(factory: sessionmaker[Session], role: SpecialFolder) -> list[bytes]:
    """The stored messages of the one mailbox's folder of this role."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
        )
        assert folder is not None
        return [
            item.mime_blob or b""
            for item in session.scalars(select(Item).where(Item.folder_id == folder.id))
        ]


async def _over_port_25(factory: sessionmaker[Session], raw: bytes, *, mail_from: str) -> None:
    """One message into an ``INBOUND_AUTH=1`` handler through ``handle_MAIL``/``RCPT``/``DATA``."""
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(inbound_auth_enabled=True, authserv_id=OWN)
    handler = InboundHandler(factory, bus=None, config=config)
    smtp_session = SmtpSession(asyncio.get_running_loop())
    # (aiosmtpd's hint says ``str``; at runtime it is the transport's peername, a tuple)
    smtp_session.peer = (PEER, 25)  # ty: ignore[invalid-assignment]
    smtp_session.host_name = "mail.attacker.example"
    envelope = Envelope()
    assert await handler.handle_MAIL(None, smtp_session, envelope, mail_from, []) == "250 OK"
    rcpt = await handler.handle_RCPT(None, smtp_session, envelope, "bob@example.com", [])
    assert rcpt == "250 OK"
    envelope.content = raw
    reply = await handler.handle_DATA(None, smtp_session, envelope)
    assert reply == "250 Message accepted for delivery"


@pytest.mark.parametrize("first", ORPHANS.values(), ids=ORPHANS)
async def test_port_25_puts_the_spoof_with_an_orphan_first_line_in_junk(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, first: bytes
) -> None:
    _dns_of_the_world(monkeypatch, spf="fail")
    await _over_port_25(factory, first + SPOOF.raw, mail_from=SPOOF.mail_from)
    assert _folder(factory, INBOX) == []
    (stored,) = _folder(factory, JUNK)
    assert b"dkim=permerror" in stored and b"dmarc=fail" in stored
    assert b"dmarc=temperror" not in stored
    # (the door writes the header block as the parser reads it, so the line that
    # continues nothing is gone from the message stored; the signatures were verified over the
    # message as it came)
    assert stored.endswith(SPOOF.raw) and not stored.endswith(first + SPOOF.raw)


async def test_port_25_puts_the_plain_spoof_in_junk_as_it_always_did(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _dns_of_the_world(monkeypatch, spf="fail")
    await _over_port_25(factory, SPOOF.raw, mail_from=SPOOF.mail_from)
    assert _folder(factory, INBOX) == []
    assert len(_folder(factory, JUNK)) == 1


async def test_port_25_puts_the_spoof_whose_extra_from_domain_never_answers_in_junk(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    silent = _silent_for_the_attacker(dns.resolver.LifetimeTimeout())
    _dns_of_the_world(monkeypatch, spf="fail", dmarc=silent)
    raw = (
        b"From: ceo@victim.example, x@attacker.example\r\nTo: bob@example.com\r\n"
        b"Subject: s\r\n\r\nnow\r\n"
    )
    await _over_port_25(factory, raw, mail_from=SPOOF.mail_from)
    assert _folder(factory, INBOX) == []
    (stored,) = _folder(factory, JUNK)
    assert b"dmarc=temperror" in stored


async def test_port_25_keeps_a_message_in_the_inbox_when_the_one_from_domains_lookup_times_out(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resolver outage: the legitimate message is stamped ``dmarc=temperror`` and delivered to
    the Inbox, as it was before this fix."""
    _dns_of_the_world(monkeypatch, spf="pass", dmarc=_raising(dns.resolver.LifetimeTimeout()))
    await _over_port_25(factory, LEGIT.raw, mail_from=LEGIT.mail_from)
    assert _folder(factory, JUNK) == []
    (stored,) = _folder(factory, INBOX)
    assert b"dmarc=temperror" in stored and stored.endswith(LEGIT.raw)


async def test_port_25_puts_the_spoof_whose_from_domain_dnspython_cannot_take_in_junk(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The production DMARC resolver, a From domain with a label of 64 characters: refused before
    any packet is sent, no timeout, and not a reason to read the victim's policy as absent. (The
    stamp is ``dmarc=permerror``: the domain is no domain name, and no
    resolver is asked; it was ``dmarc=temperror``, the resolver's refusal.)"""
    _dns_of_the_world(monkeypatch, spf="fail", real_dmarc=True)
    attempts = _no_network(monkeypatch)
    raw = f"From: ceo@{'a' * 64}.victim.example\r\nTo: bob@example.com\r\n\r\nnow\r\n".encode()
    await _over_port_25(factory, raw, mail_from=SPOOF.mail_from)
    assert attempts == []
    assert _folder(factory, INBOX) == []
    (stored,) = _folder(factory, JUNK)
    assert b'dmarc=permerror reason="From domain is not a valid domain name"' in stored


async def test_port_25_puts_the_spoof_whose_from_cannot_be_read_in_junk(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _dns_of_the_world(monkeypatch, spf="fail")
    await _over_port_25(factory, _nested_from("ceo@victim.example"), mail_from=SPOOF.mail_from)
    assert _folder(factory, INBOX) == []
    (stored,) = _folder(factory, JUNK)
    assert b"dmarc=temperror" in stored


@pytest.mark.parametrize("first", ORPHANS.values(), ids=ORPHANS)
async def test_port_25_puts_the_legitimate_message_with_an_orphan_first_line_in_the_inbox(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, first: bytes
) -> None:
    _dns_of_the_world(monkeypatch, spf="pass")
    await _over_port_25(factory, first + LEGIT.raw, mail_from=LEGIT.mail_from)
    assert _folder(factory, JUNK) == []
    (stored,) = _folder(factory, INBOX)
    assert b"dmarc=pass" in stored and b"dkim=permerror" in stored


async def test_port_25_puts_a_message_the_authentication_raised_on_in_junk(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a malformed message: a stage that breaks. Delivered all the same, to Junk."""
    _dns_of_the_world(monkeypatch, spf="pass")
    monkeypatch.setattr(inbound_module, "evaluate_dmarc", _raising(RuntimeError("dmarc")))
    await _over_port_25(factory, LEGIT.raw, mail_from=LEGIT.mail_from)
    assert _folder(factory, INBOX) == []
    (stored,) = _folder(factory, JUNK)
    assert b"dmarc=temperror" in stored and stored.endswith(LEGIT.raw)


def test_five_slow_dkim_signatures_do_not_leave_dmarc_without_time(clock: Clock) -> None:
    """Five signatures whose key lookups each take just under the lookup timeout
    used to spend the whole budget before DMARC read the policy of the victim's organizational
    domain, which became ``temperror`` in the Inbox. DKIM has its own share now."""
    signatures = b"".join(
        SIGNATURE.replace(b"s=sel", b"s=sel%d" % n)
        for n in range(inbound_module.MAX_DKIM_SIGNATURES)
    )
    raw = b"From: ceo@finance.victim.example\r\nTo: bob@example.com\r\nSubject: s\r\n\r\nnow\r\n"
    asked: list[str] = []

    def resolver(name: str) -> str | None:
        asked.append(name)
        return "v=DMARC1; p=reject; sp=reject" if name == f"_dmarc.{VICTIM}" else None

    stamped, disposition = _authenticate(
        SPOOF,
        raw=signatures + raw,
        spf_resolver=_slow(clock, 0.1, ("fail", "slow")),
        dkim_dnsfunc=_slow(clock, 3.98, None),
        dmarc_resolver=resolver,
    )
    assert f"_dmarc.{VICTIM}" in asked
    assert disposition == JUNK
    assert "dmarc=fail" in _authres(stamped) and "(p=reject)" in _authres(stamped)
