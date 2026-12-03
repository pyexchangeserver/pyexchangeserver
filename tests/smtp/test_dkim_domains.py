"""MD1: per-domain DKIM signing, ``dkim-keygen``, and the relay / startup messages in the logger."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import stat
from pathlib import Path
from typing import cast

import dkim
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from pyexchangeserver.__main__ import _dkim_signer, relay_loop
from pyexchangeserver.admin import cli
from pyexchangeserver.admin.dkim_keygen import KeygenError, generate_key
from pyexchangeserver.config import Config, parse_dkim_keys
from pyexchangeserver.smtp.outbound import (
    DkimSigner,
    OutboundRelay,
    dkim_from_domains,
    make_domain_dkim_signer,
)


def _pair() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(der)


def _mail(sender: str) -> bytes:
    return (
        f"From: {sender}\r\nTo: bob@other.example\r\nSubject: Hi\r\n"
        "Date: Fri, 16 Oct 2026 10:00:00 +0000\r\nMessage-ID: <a@x>\r\n\r\nhello\r\n"
    ).encode()


def _d(signed: bytes) -> str | None:
    match = re.search(rb"DKIM-Signature:.*?\bd=([^;\s]+)", signed, re.S)
    return match.group(1).decode() if match else None


@pytest.fixture
def keys(tmp_path: Path) -> dict[str, tuple[Path, bytes]]:
    out = {}
    for name in ("example.org", "example.net"):
        pem, txt = _pair()
        path = tmp_path / f"{name}.pem"
        path.write_bytes(pem)
        out[name] = (path, txt)
    return out


def _built(config: Config) -> DkimSigner:
    signer = _dkim_signer(config)
    assert signer is not None
    return signer


def _config(keys: dict[str, tuple[Path, bytes]]) -> Config:
    return Config(
        dkim_domain="example.org",
        dkim_selector="s1",
        dkim_key_path=keys["example.org"][0],
        dkim_keys=(("example.net", "s2", keys["example.net"][0]),),
    )


def test_two_domains_sign_with_their_own_d_and_verify(keys) -> None:
    signer = _dkim_signer(_config(keys))
    assert signer is not None
    dns = {
        b"s1._domainkey.example.org.": keys["example.org"][1],
        b"s2._domainkey.example.net.": keys["example.net"][1],
    }

    def lookup(name, timeout=5):  # noqa: ANN001, ANN202
        return dns.get(name if isinstance(name, bytes) else name.encode())

    for sender, domain in (("a@example.org", "example.org"), ("a@example.net", "example.net")):
        signed = signer(_mail(sender))
        assert _d(signed) == domain
        assert dkim.verify(signed, dnsfunc=lookup)


def test_a_subdomain_from_is_signed_by_its_parent_key(keys) -> None:
    signed = _built(_config(keys))(_mail("a@mail.example.net"))
    assert _d(signed) == "example.net"


def test_a_domain_without_a_key_falls_back_to_the_primary(keys) -> None:
    signed = _built(_config(keys))(_mail("a@other.example"))
    assert _d(signed) == "example.org"


def test_no_primary_key_leaves_other_domains_unsigned(keys) -> None:
    config = Config(dkim_keys=(("example.net", "s2", keys["example.net"][0]),))
    signer = _dkim_signer(config)
    assert signer is not None
    assert _d(signer(_mail("a@example.net"))) == "example.net"
    unsigned = _mail("a@example.org")
    assert signer(unsigned) == unsigned


def test_primary_only_config_signs_exactly_as_before(keys) -> None:
    config = Config(
        dkim_domain="example.org", dkim_selector="s1", dkim_key_path=keys["example.org"][0]
    )
    signer = _built(config)
    assert _d(signer(_mail("a@example.net"))) == "example.org"  # the old behaviour, any From


def test_a_bad_extra_key_warns_through_the_logger_and_that_domain_falls_back(
    keys, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad = tmp_path / "bad.pem"
    bad.write_bytes(b"not a key")
    config = Config(
        dkim_domain="example.org",
        dkim_selector="s1",
        dkim_key_path=keys["example.org"][0],
        dkim_keys=(("example.net", "s2", bad), ("gone.example", "s3", tmp_path / "missing.pem")),
    )
    with caplog.at_level(logging.WARNING, logger="pyexchangeserver"):
        signer = _dkim_signer(config)
    texts = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("example.net" in t and "unusable" in t for t in texts)
    assert any("gone.example" in t and "unreadable" in t for t in texts)
    assert signer is not None
    assert _d(signer(_mail("a@example.net"))) == "example.org"  # fell back to the primary


def test_a_bad_primary_key_warns_through_the_logger(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = Config(
        dkim_domain="example.org", dkim_selector="s1", dkim_key_path=tmp_path / "missing.pem"
    )
    with caplog.at_level(logging.WARNING, logger="pyexchangeserver"):
        assert _dkim_signer(config) is None
    assert any(
        r.levelno == logging.WARNING and "unreadable" in r.getMessage() for r in caplog.records
    )


def test_from_domains_reads_the_from_header_only() -> None:
    mime = b'From: "Doe, J" <J@Example.NET.>, b@example.org\r\nSender: s@x.example\r\n\r\nbody'
    assert dkim_from_domains(mime) == ["example.net", "example.org"]
    assert dkim_from_domains(b"") == []
    assert dkim_from_domains(b"Subject: none\r\n\r\n") == []


def test_signer_choice_uses_the_first_from_domain_with_a_key() -> None:
    calls: list[str] = []

    def make(name: str):  # noqa: ANN202
        return lambda mime: (calls.append(name), mime)[1]

    signer = make_domain_dkim_signer({"b.example": make("b")}, make("default"))
    signer(b"From: x@a.example, y@b.example\r\n\r\n")
    signer(b"From: x@a.example\r\n\r\n")
    assert calls == ["b", "default"]


def test_dkim_keys_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    keys, bad = parse_dkim_keys(
        "Example.NET:s2:/k/a.pem, mail.x.org : s3 :C:/keys/b.pem,,"
        "nosel:,example.net:s9:/k/dup.pem,@x:s:/p,example.org:s:/p",
        "example.org",
    )
    assert keys == (
        ("example.net", "s2", Path("/k/a.pem")),
        ("mail.x.org", "s3", Path("C:/keys/b.pem")),
    )
    assert bad == ("nosel", "example.net", "@x", "example.org")
    monkeypatch.setenv("PYEXCHANGE_DKIM_KEYS", "example.net:s2:/k/a.pem")
    monkeypatch.delenv("PYEXCHANGE_DKIM_DOMAIN", raising=False)
    config = Config.from_env()
    assert config.dkim_keys == (("example.net", "s2", Path("/k/a.pem")),)
    assert config.dkim_keys_invalid == ()


# ---- dkim-keygen ----------------------------------------------------------------------------


def test_keygen_writes_a_private_key_and_a_record_that_verifies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "keys"
    assert cli.main(["dkim-keygen", "Example.NET.", "--selector", "S2", "--dir", str(out_dir)]) == 0
    path = out_dir / "example.net.s2.pem"
    assert path.exists()
    if os.name == "posix":  # Windows has no owner/group/other mode bits (it reports 0o666)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    pem = path.read_bytes()
    private = serialization.load_pem_private_key(pem, None)
    assert isinstance(private, rsa.RSAPrivateKey)
    assert private.key_size == 2048
    out = capsys.readouterr().out
    assert "BEGIN" not in out and base64.b64encode(pem[:20]).decode() not in out
    assert "s2._domainkey.example.net" in out
    assert f"PYEXCHANGE_DKIM_KEYS=...,example.net:s2:{path.resolve()}" in out
    strings = re.findall(r'"([^"]*)"', out)
    assert len(strings) >= 2 and all(len(s) <= 255 for s in strings)
    txt = "".join(strings).encode()
    assert txt.startswith(b"v=DKIM1; k=rsa; p=")
    # the printed public key verifies a signature made with the written private key
    signed = dkim.sign(_mail("a@example.net"), b"s2", b"example.net", pem) + _mail("a@example.net")
    assert dkim.verify(signed, dnsfunc=lambda name, timeout=5: txt)


def test_keygen_refuses_to_overwrite(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    existing = tmp_path / "example.net.default.pem"
    existing.write_bytes(b"keep me")
    assert cli.main(["dkim-keygen", "example.net", "--dir", str(tmp_path)]) == 1
    assert existing.read_bytes() == b"keep me"
    assert "already exists" in capsys.readouterr().err


@pytest.mark.parametrize("domain", ["", "nodot", "a b.example", "x@y.example", "-a.example"])
def test_keygen_refuses_a_bad_domain(tmp_path: Path, domain: str) -> None:
    with pytest.raises(KeygenError):
        generate_key(domain, "default", tmp_path)


# ---- L1: the messages reach the logger ------------------------------------------------------


class _BrokenRelay:
    def __init__(self) -> None:
        self.calls = 0

    async def process_once(self) -> int:
        self.calls += 1
        raise RuntimeError("smtp relay exploded")

    run = OutboundRelay.run  # type: ignore[assignment]  # stand-in: only the pass fails


async def test_relay_error_reaches_the_logger_and_the_worker_keeps_going(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    relay = _BrokenRelay()
    with caplog.at_level(logging.WARNING, logger="pyexchangeserver"):
        task = asyncio.create_task(relay_loop(cast(OutboundRelay, relay), 0.01))
        await asyncio.sleep(0.15)
        task.cancel()
    assert relay.calls >= 2  # still running after the first failure
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors
    assert "relay error" in errors[0].getMessage()
    assert "smtp relay exploded" in errors[0].getMessage()
    assert errors[0].exc_info is not None
    assert "relay error" not in capsys.readouterr().out  # not print()ed any more


async def test_bind_failure_warning_reaches_the_logger(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    from pyexchangeserver.__main__ import _bind_per_host

    async def bind_one(host: str) -> None:
        raise OSError("address in use")

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver"):
        assert await _bind_per_host("SMTP", ("127.0.0.1",), bind_one) == []
    assert any("SMTP bind on 127.0.0.1 failed" in r.getMessage() for r in caplog.records)
    assert capsys.readouterr().out == ""
