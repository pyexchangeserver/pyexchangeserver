"""P-3: ``alerts-configure`` makes the root helper POST to the ntfy server and ping the health-check
URL. An elevated admin could name a loopback, private or link-local host and read a success or a
failure back; the helper now refuses such a literal, ``localhost`` and the names that only mean
"this network" (single labels, ``.local``, ``.internal``, ``.lan``), and any address written the
old inet_aton ways (``127.1``, ``0x7f.0.0.1``, ``2130706433``) that the resolver reads as one."""

from __future__ import annotations

from typing import Any

import pytest

import pyx_admin_helper as helper

SCHEMA = helper.VERBS["alerts-configure"].schema


def args(**kw: Any) -> dict[str, Any]:
    base = {
        "ntfy_server": "https://ntfy.example.invalid",
        "ntfy_topic": "topic-1",
        "healthcheck_url": "",
        "overwrite": True,
    }
    return {**base, **kw}


BAD_HOSTS = [
    "127.0.0.1",
    "127.0.0.1:8080",
    "127.1",
    "0x7f.0.0.1",
    "2130706433",
    "017700000001",
    "10.0.0.5",
    "172.16.4.4",
    "192.168.1.1",
    "169.254.169.254",
    "100.64.0.1",
    "0.0.0.0",
    "localhost",
    "LOCALHOST:443",
    "ntfy.localhost",
    "intranet",
    "printer.local",
    "box.internal",
    "nas.lan",
    "router.home.arpa",
]
GOOD_HOSTS = ["ntfy.sh", "ntfy.example.invalid", "ntfy.example.com:8443", "8.8.8.8x.example.com"]


@pytest.mark.parametrize("host", BAD_HOSTS)
def test_ntfy_server_refuses_internal_hosts(host: str) -> None:
    with pytest.raises(helper.BadRequest):
        helper.validate(SCHEMA, args(ntfy_server=f"https://{host}"))


@pytest.mark.parametrize("host", BAD_HOSTS)
def test_health_check_url_refuses_internal_hosts(host: str) -> None:
    with pytest.raises(helper.BadRequest):
        helper.validate(SCHEMA, args(healthcheck_url=f"https://{host}/ping/abc"))


@pytest.mark.parametrize("host", GOOD_HOSTS)
def test_public_names_still_pass(host: str) -> None:
    out = helper.validate(
        SCHEMA, args(ntfy_server=f"https://{host}", healthcheck_url=f"https://{host}/ping/abc")
    )
    assert out["ntfy_server"] == f"https://{host}"


def test_an_ipv6_literal_never_matched_the_schema() -> None:
    for url in ("https://[::1]", "https://[fe80::1]:443", "https://[fd00::1]/x"):
        with pytest.raises(helper.BadRequest):
            helper.validate(SCHEMA, args(ntfy_server=url))
        with pytest.raises(helper.BadRequest):
            helper.validate(SCHEMA, args(healthcheck_url=url))


def test_the_backup_endpoint_is_not_touched() -> None:
    """A private S3 (a MinIO on the LAN) is a legitimate backup target; only the alert hosts are
    held to a public name."""
    schema = helper.VERBS["backup-configure"].schema
    helper.validate(
        schema,
        {
            "endpoint": "https://10.0.0.9:9000",
            "bucket": "my-bucket",
            "access_key_id": "AKIAEXAMPLE123",
            "secret_access_key": "abc/DEF+123=ghi",
            "overwrite": True,
        },
    )
