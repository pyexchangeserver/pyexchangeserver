"""A renewed TLS certificate is picked up without a restart (tlsreload.py)."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import ssl
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from pyexchangeserver.config import Config
from pyexchangeserver.tlsreload import CertWatcher, describe_certificate, make_cert_watcher


def _make_pair(directory: Path, name: str, cn: str) -> tuple[Path, Path, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=90))
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / f"{name}-cert.pem"
    key_path = directory / f"{name}-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path, cert.public_bytes(serialization.Encoding.DER)


def _link(live: Path, cert: Path, key: Path) -> tuple[Path, Path]:
    """live/fullchain.pem and live/privkey.pem as symlinks, like the Let's Encrypt cache."""
    live.mkdir(exist_ok=True)
    cl, kl = live / "fullchain.pem", live / "privkey.pem"
    for link, target in ((cl, cert), (kl, key)):
        tmp = link.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(target)
        tmp.replace(link)  # atomic repoint
    return cl, kl


async def _peer_der(port: int) -> bytes:
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.check_hostname = False
    client.verify_mode = ssl.CERT_NONE
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=client)
    sslobj = writer.get_extra_info("ssl_object")
    der = sslobj.getpeercert(binary_form=True)
    writer.close()
    await writer.wait_closed()
    del reader
    return der


@pytest.fixture
def two_pairs(tmp_path: Path):
    a = _make_pair(tmp_path, "a", "old.example")
    b = _make_pair(tmp_path, "b", "new.example")
    return a, b


async def _serve(ctx: ssl.SSLContext):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.readline():
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx)
    return server, server.sockets[0].getsockname()[1]


async def test_symlink_repoint_gives_new_handshakes_the_new_cert_and_keeps_old_connections(
    tmp_path: Path, two_pairs, caplog: pytest.LogCaptureFixture
) -> None:
    (ac, ak, a_der), (bc, bk, b_der) = two_pairs
    cert, key = _link(tmp_path / "live", ac, ak)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    watcher = CertWatcher(ctx, cert, key, interval=1)
    server, port = await _serve(ctx)
    try:
        # an established connection, opened before the swap
        client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client.check_hostname = False
        client.verify_mode = ssl.CERT_NONE
        reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=client)
        assert writer.get_extra_info("ssl_object").getpeercert(binary_form=True) == a_der

        assert await watcher.check_once() is False  # nothing changed yet
        assert await _peer_der(port) == a_der

        _link(tmp_path / "live", bc, bk)  # the renewal
        with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
            assert await watcher.check_once() is True
        assert await _peer_der(port) == b_der  # NEW handshake: new certificate
        assert await watcher.check_once() is False  # and only once
        info = [r.getMessage() for r in caplog.records if "reloaded" in r.getMessage()]
        assert len(info) == 1
        assert "CN=new.example" in info[0] and "notAfter=" in info[0] and "sha256=" in info[0]
        assert "PRIVATE" not in info[0]

        # the old connection still works
        writer.write(b"ping\n")
        await writer.drain()
        assert await asyncio.wait_for(reader.readline(), 5) == b"ping\n"
        writer.close()
    finally:
        server.close()
        await server.wait_closed()


async def test_mismatched_pair_keeps_the_old_cert_and_warns_once(
    tmp_path: Path, two_pairs, caplog: pytest.LogCaptureFixture
) -> None:
    (ac, ak, a_der), (bc, bk, _b) = two_pairs
    cert, key = _link(tmp_path / "live", ac, ak)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    watcher = CertWatcher(ctx, cert, key, interval=1)
    server, port = await _serve(ctx)
    try:
        _link(tmp_path / "live", bc, ak)  # new certificate, OLD key
        with caplog.at_level(logging.WARNING, logger="pyexchangeserver"):
            assert await watcher.check_once() is False
            assert await watcher.check_once() is False  # retried, no second warning
        warns = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warns) == 1 and "still serving the previous certificate" in warns[0].getMessage()
        assert await _peer_der(port) == a_der
        # the operator fixes it: the matching key arrives and the next check succeeds
        _link(tmp_path / "live", bc, bk)
        assert await watcher.check_once() is True
    finally:
        server.close()
        await server.wait_closed()


async def test_truncated_file_keeps_the_old_cert_and_warns(
    tmp_path: Path, two_pairs, caplog: pytest.LogCaptureFixture
) -> None:
    (ac, ak, a_der), _ = two_pairs
    cert, key = _link(tmp_path / "live", ac, ak)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    watcher = CertWatcher(ctx, cert, key, interval=1)
    server, port = await _serve(ctx)
    try:
        bad = tmp_path / "truncated.pem"
        bad.write_bytes(ac.read_bytes()[:80])
        _link(tmp_path / "live", bad, ak)
        with caplog.at_level(logging.WARNING, logger="pyexchangeserver"):
            assert await watcher.check_once() is False
        assert any("could not be reloaded" in r.getMessage() for r in caplog.records)
        assert await _peer_der(port) == a_der
    finally:
        server.close()
        await server.wait_closed()


async def test_in_place_rewrite_is_detected(tmp_path: Path, two_pairs) -> None:
    (ac, ak, _a), (bc, bk, b_der) = two_pairs
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    cert.write_bytes(ac.read_bytes())
    key.write_bytes(ak.read_bytes())
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    watcher = CertWatcher(ctx, cert, key, interval=1)
    server, port = await _serve(ctx)
    try:
        key.write_bytes(bk.read_bytes())
        cert.write_bytes(bc.read_bytes())
        assert await watcher.check_once() is True
        assert await _peer_der(port) == b_der
    finally:
        server.close()
        await server.wait_closed()


async def test_run_loop_reloads_on_its_own(tmp_path: Path, two_pairs) -> None:
    (ac, ak, _a), (bc, bk, b_der) = two_pairs
    cert, key = _link(tmp_path / "live", ac, ak)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    watcher = CertWatcher(ctx, cert, key, interval=0.05)
    server, port = await _serve(ctx)
    task = asyncio.create_task(watcher.run())
    try:
        _link(tmp_path / "live", bc, bk)
        for _ in range(100):
            if await _peer_der(port) == b_der:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the watcher never reloaded")
    finally:
        task.cancel()
        server.close()
        await server.wait_closed()


def test_describe_certificate_has_cn_expiry_and_fingerprint(tmp_path: Path) -> None:
    c, _k, der = _make_pair(tmp_path, "x", "mail.example")
    text = describe_certificate(c)
    import hashlib

    assert "CN=mail.example" in text
    assert hashlib.sha256(der).hexdigest()[:16] in text


def test_interval_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_TLS_RELOAD_INTERVAL", raising=False)
    assert Config.from_env().tls_reload_interval == 3600.0
    monkeypatch.setenv("PYEXCHANGE_TLS_RELOAD_INTERVAL", "0")
    c = Config.from_env()
    assert c.tls_reload_interval == 0 and not c.tls_reload_invalid
    monkeypatch.setenv("PYEXCHANGE_TLS_RELOAD_INTERVAL", "90")
    assert Config.from_env().tls_reload_interval == 90
    for bad in ("soon", "-5", "nan", "inf"):
        monkeypatch.setenv("PYEXCHANGE_TLS_RELOAD_INTERVAL", bad)
        c = Config.from_env()
        assert c.tls_reload_interval == 3600.0 and c.tls_reload_invalid


def test_interval_zero_disables_the_watcher(tmp_path: Path) -> None:
    c, k, _der = _make_pair(tmp_path, "z", "z.example")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(c, k)
    on = Config(tls_cert=c, tls_key=k, tls_reload_interval=60)
    assert make_cert_watcher(ctx, on) is not None
    assert make_cert_watcher(ctx, Config(tls_cert=c, tls_key=k, tls_reload_interval=0)) is None
    assert make_cert_watcher(None, on) is None
