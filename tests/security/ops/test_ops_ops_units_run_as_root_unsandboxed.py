"""The ops jobs run as root with no systemd sandboxing.

The finding has two halves. The main one is on the box only: ``pyexchangeserver.service`` has no
``User=`` and no hardening (``systemd-analyze security``: 9.6 UNSAFE; ``NoNewPrivileges=no``,
``ProtectSystem=no``, ``PrivateTmp=no``, the full capability set, ``UMask=0022``), so a
code-execution bug in anything that parses what anonymous clients and hostile senders send (the C
HTTP parser, expat, zlib/zipfile for DMARC reports, sqlite3, argon2, nh3) is root on a box that
also holds the backup key, both DKIM keys and every other project. That unit is not in the repo and
no test can see it; the drop-in that fixes it, and its offline score (4.3 OK), were reported with
the finding.

This file covers the half that IS in the repo: ``deployment/ops/*.service``, installed by
``install.sh``. ``pyx-dmarc-digest.service`` runs ``pyexchange-admin dmarc-report`` over hostile
report attachments with every ``PYEXCHANGE_*`` value in its environment; ``pyx-monitor``,
``pyx-config-backup`` (which holds the plaintext secrets bundle) and ``pyx-restore-drill`` run
unsandboxed as well. Only ``litestream.service`` carries the baseline.

Secure behaviour asserted here: every unit this directory installs has at least the baseline
``litestream.service`` already has and that no job here needs to do without: ``NoNewPrivileges=yes``
(no setuid/setcap escalation from a compromised job), ``PrivateTmp=yes`` (no shared /tmp) and
``ProtectSystem=full`` or ``strict`` (``/usr`` and ``/etc`` read-only).
"""

from __future__ import annotations

from pathlib import Path

import pytest

OPS_DIR = Path(__file__).resolve().parents[3] / "deployment" / "ops"
UNITS = sorted(OPS_DIR.glob("*.service"))

BASELINE = {
    "NoNewPrivileges": {"yes", "true", "1", "on"},
    "PrivateTmp": {"yes", "true", "1", "on"},
    "ProtectSystem": {"full", "strict"},
}


def _service_section(unit: Path) -> dict[str, str]:
    """``Key=Value`` lines of the ``[Service]`` section (a repeated key keeps its last value)."""
    values: dict[str, str] = {}
    in_service = False
    for raw in unit.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_service = line == "[Service]"
        elif in_service and "=" in line and not line.startswith(("#", ";")):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def test_ops3_the_units_under_test_are_found() -> None:
    """Harness check: litestream plus the four timer jobs."""
    names = {u.name for u in UNITS}
    assert {
        "litestream.service",
        "pyx-monitor.service",
        "pyx-config-backup.service",
        "pyx-restore-drill.service",
        "pyx-dmarc-digest.service",
    } <= names


@pytest.mark.parametrize("unit", UNITS, ids=lambda u: u.name)
def test_ops3_every_installed_unit_has_the_sandbox_baseline(unit: Path) -> None:
    service = _service_section(unit)
    missing = {
        key: sorted(allowed)
        for key, allowed in BASELINE.items()
        if service.get(key, "").strip().lower() not in allowed
    }
    assert not missing, (
        f"{unit.name} runs as {service.get('User', 'root')} without {missing}: a code-execution "
        f"bug in what it parses is unconfined root (litestream.service already sets all three)"
    )
