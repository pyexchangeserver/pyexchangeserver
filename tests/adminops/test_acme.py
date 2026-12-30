"""The ACME client against an in-process server that verifies what it receives."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from pyexchangeserver.adminops.acme import (
    AcmeClient,
    AcmeError,
    CertStore,
    ChallengeFailed,
    ChallengeResponder,
    RateLimited,
    leaf_info,
    needs_renewal,
    renew_if_due,
    write_atomic,
)

from .fake_acme import FakeAcme, in_the_second_certificate

DOMAINS = ["mail.example.com", "webmail.example.com", "autodiscover.example.com"]


async def _no_sleep(_seconds: float) -> None:
    return None


@dataclass
class Rig:
    acme: FakeAcme
    responder: ChallengeResponder
    directory: str

    def client(self) -> AcmeClient:
        return AcmeClient(self.responder, directory_url=self.directory, sleep=_no_sleep)


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    responder = ChallengeResponder()
    port80 = web.Application()
    port80.router.add_get("/.well-known/acme-challenge/{token}", responder.aiohttp_handler)
    challenge_server = TestServer(port80)
    await challenge_server.start_server()
    acme = FakeAcme(str(challenge_server.make_url("")).rstrip("/"))
    acme_server = TestServer(acme.app())
    await acme_server.start_server()
    acme.base = str(acme_server.make_url("")).rstrip("/")
    try:
        yield Rig(acme, responder, acme.base + "/directory")
    finally:
        await acme_server.close()
        await challenge_server.close()


async def test_success_issues_a_chain_for_all_names(rig: Rig) -> None:
    issued = await rig.client().obtain_certificate(DOMAINS)
    assert issued.domains == tuple(DOMAINS)
    certs = x509.load_pem_x509_certificates(issued.chain_pem)
    assert len(certs) == 2  # leaf, then the CA
    not_after, names = leaf_info(issued.chain_pem)
    assert names == frozenset(DOMAINS)
    assert timedelta(days=89) < not_after - datetime.now(UTC) < timedelta(days=91)
    # the key that came back is the one the certificate (and so the CSR) was made for
    key = serialization.load_pem_private_key(issued.key_pem, password=None)
    assert key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    ) == certs[0].public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    assert rig.acme.csr_names and sorted(rig.acme.csr_names) == sorted(DOMAINS)
    assert rig.acme.log == ["new-acct", "new-order", "finalize"]
    # the answers were removed again after validation
    assert rig.responder._answers == {}


async def test_bad_nonce_is_retried(rig: Rig) -> None:
    rig.acme.reject_nonce_times = 2
    issued = await rig.client().obtain_certificate(["mail.example.com"])
    assert issued.domains == ("mail.example.com",)


async def test_bad_nonce_forever_gives_up(rig: Rig) -> None:
    rig.acme.reject_nonce_times = 99
    with pytest.raises(AcmeError, match="nonce"):
        await rig.client().obtain_certificate(["mail.example.com"])


async def test_invalid_challenge_explains_itself(rig: Rig) -> None:
    rig.acme.fail_challenge = "Timeout during connect (likely firewall problem)"
    with pytest.raises(ChallengeFailed) as info:
        await rig.client().obtain_certificate(["mail.example.com"])
    assert info.value.domain == "mail.example.com"
    assert "firewall" in str(info.value) and "port 80" in str(info.value)
    assert rig.responder._answers == {}


async def test_unserved_answer_on_port_80_is_invalid(rig: Rig) -> None:
    # a client whose responder is not the one port 80 serves: the server fetches a 404
    client = AcmeClient(ChallengeResponder(), directory_url=rig.directory, sleep=_no_sleep)
    with pytest.raises(ChallengeFailed, match="Invalid response"):
        await client.obtain_certificate(["mail.example.com"])


async def test_rate_limit_carries_retry_after(rig: Rig) -> None:
    rig.acme.rate_limit_new_order = True
    with pytest.raises(RateLimited) as info:
        await rig.client().obtain_certificate(["mail.example.com"])
    assert info.value.retry_after == 3600
    assert info.value.status == 429
    assert "too many new orders" in str(info.value)


async def test_signature_is_really_checked(rig: Rig) -> None:
    client = rig.client()
    await client.ensure_account()
    other = rig.client()  # a different account key claiming the first one's kid
    other._kid = client._kid
    with pytest.raises(AcmeError, match="JWS verification failed"):
        await other.obtain_certificate(["mail.example.com"])


async def test_rejects_bad_domain_names_before_asking(rig: Rig) -> None:
    for bad in (["bad_name.example.com"], [], ["a b.example.com"], ["localhost"]):
        with pytest.raises(AcmeError, match="valid host names"):
            await rig.client().obtain_certificate(bad)
    assert rig.acme.log == []


def test_responder_refuses_unsafe_tokens() -> None:
    r = ChallengeResponder()
    r.add("abc-DEF_123", "abc-DEF_123.thumb")
    assert r.answer("abc-DEF_123") == "abc-DEF_123.thumb"
    assert r.answer("other") is None
    with pytest.raises(AcmeError):
        r.add("../etc/passwd", "x")


async def test_store_renewal_and_file_modes(rig: Rig, tmp_path: Path) -> None:
    store = CertStore(tmp_path / "tls")
    issued = await renew_if_due(store, rig.responder, DOMAINS, directory_url=rig.directory)
    assert issued is not None
    assert stat.S_IMODE(store.key_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.account_key_path.stat().st_mode) == 0o600
    assert store.chain_path.read_bytes() == issued.chain_pem
    # fresh: no renewal; the account key is reused
    first_account = store.account_key_path.read_bytes()
    assert await renew_if_due(store, rig.responder, DOMAINS, directory_url=rig.directory) is None
    # 61 days on it has 29 left: renew
    later = datetime.now(UTC) + timedelta(days=61)
    again = await renew_if_due(
        store, rig.responder, DOMAINS, directory_url=rig.directory, now=later
    )
    assert again is not None and store.account_key_path.read_bytes() == first_account
    assert [p.name for p in store.directory.iterdir() if p.name.startswith(".")] == []


async def test_an_answer_that_comes_in_pieces_is_read_to_its_end(rig: Rig) -> None:
    """A chain of a few kilobytes can arrive in more than one piece. The first piece was taken for
    the whole: with the cut behind the first certificate, nothing noticed."""
    rig.acme.chain_in_pieces = True
    issued = await rig.client().obtain_certificate(DOMAINS)
    assert issued.chain_pem == rig.acme.certs["1"]
    assert len(x509.load_pem_x509_certificates(issued.chain_pem)) == 2


def _pair(store: CertStore) -> tuple[bytes, bytes]:
    return store.chain_path.read_bytes(), store.key_path.read_bytes()


async def _stored(rig: Rig, directory: Path) -> CertStore:
    """A store with a pair of its own, ordered without the pauses of :func:`renew_if_due`."""
    store = CertStore(directory / "tls")
    store.save(await rig.client().obtain_certificate(DOMAINS))
    return store


def _leftovers(store: CertStore) -> list[str]:
    return [p.name for p in store.directory.iterdir() if p.name.startswith(".")]


async def test_a_damaged_download_is_refused_and_the_stored_pair_stays(
    rig: Rig, tmp_path: Path
) -> None:
    store = await _stored(rig, tmp_path)
    before = _pair(store)
    rig.acme.damage = lambda chain: chain[: in_the_second_certificate(chain)]
    later = datetime.now(UTC) + timedelta(days=61)
    with pytest.raises(AcmeError, match="damaged"):
        await renew_if_due(store, rig.responder, DOMAINS, directory_url=rig.directory, now=later)
    assert _pair(store) == before and store.usable()
    assert _leftovers(store) == []


@pytest.mark.parametrize("damage", ["a cut chain", "another key", "no key", "no chain"])
async def test_a_stored_pair_that_no_server_could_start_with_is_due(
    rig: Rig, tmp_path: Path, damage: str
) -> None:
    """Its first certificate names the hosts and is good for months, so nothing was ordered."""
    store = await _stored(rig, tmp_path)
    assert store.usable() and not store.due(DOMAINS)
    if damage == "a cut chain":
        chain = store.chain_path.read_bytes()
        store.chain_path.write_bytes(chain[: in_the_second_certificate(chain)])
        assert not needs_renewal(store.current_chain(), DOMAINS)
    elif damage == "another key":
        store.key_path.write_bytes((await rig.client().obtain_certificate(DOMAINS)).key_pem)
    elif damage == "no key":
        store.key_path.unlink()
    else:
        store.chain_path.unlink()
    assert not store.usable() and store.due(DOMAINS)
    assert await renew_if_due(store, rig.responder, DOMAINS, directory_url=rig.directory)
    assert store.usable() and not store.due(DOMAINS)


async def test_when_the_chain_cannot_follow_its_key_the_old_key_goes_back(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old chain beside the new key kept the server from starting again."""
    store = await _stored(rig, tmp_path)
    before = _pair(store)
    issued = await rig.client().obtain_certificate(DOMAINS)
    replace = os.replace

    def disk_full(src: str | Path, dst: str | Path) -> None:
        if Path(dst) == store.chain_path:
            raise OSError(errno.ENOSPC, "No space left on device")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", disk_full)
    with pytest.raises(OSError, match="No space left"):
        store.save(issued)
    assert _pair(store) == before and store.usable()
    assert _leftovers(store) == []
    monkeypatch.undo()
    store.save(issued)
    assert _pair(store) == (issued.chain_pem, issued.key_pem)
    assert _leftovers(store) == []


def test_needs_renewal_decisions() -> None:
    assert needs_renewal(None, DOMAINS)
    assert needs_renewal(b"not a certificate", DOMAINS)


async def test_renewal_threshold_and_changed_names(rig: Rig) -> None:
    issued = await rig.client().obtain_certificate(DOMAINS)
    now = datetime.now(UTC)
    assert not needs_renewal(issued.chain_pem, DOMAINS, now=now + timedelta(days=59))
    assert needs_renewal(issued.chain_pem, DOMAINS, now=now + timedelta(days=61))
    assert needs_renewal(issued.chain_pem, DOMAINS[:2], now=now)
    assert needs_renewal(issued.chain_pem, [*DOMAINS, "extra.example.com"], now=now)


def test_write_atomic_keeps_old_file_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "k.pem"
    write_atomic(target, b"one", 0o600)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    with pytest.raises(TypeError):
        write_atomic(target, "text, not bytes", 0o600)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    assert target.read_bytes() == b"one"
    assert [p.name for p in target.parent.iterdir()] == ["k.pem"]
