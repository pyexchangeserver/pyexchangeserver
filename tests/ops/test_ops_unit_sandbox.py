"""What the baseline test does not pin.

``tests/security/ops/test_ops_ops_units_run_as_root_unsandboxed.py`` pins the three-line
sandbox baseline (NoNewPrivileges, PrivateTmp, ProtectSystem) on every ``*.service`` here. This file
pins the rest of the fix:

* the weekly DMARC digest parses hostile report attachments, so it has a memory cap (a flat flood of
  small XML elements costs about 35 times its size: about 1.8 GiB at the 50 MB limit, against 67 MiB
  for a normal week) and ``OOMPolicy=continue``, so the job itself reports a killed child;
* the main unit's own sandbox (``pyexchangeserver-nonroot.service``): it must keep what the server
  needs and hide nothing the server reads; the old root unit's drop-in is gone and ``install.sh``
  installs no drop-in;
* every unit is accepted by ``systemd-analyze verify`` with no unknown or
  misspelt directive (skipped where systemd-analyze is not installed).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from .test_ops_install import INSTALL, OPS, fake_litestream

SERVER_UNIT = OPS / "pyexchangeserver-nonroot.service"
DEFAULT_DB = "/var/lib/pyexchange/pyexchange.db"
MIB = 2**20
GIB = 2**30

#: What the main unit reads or writes on the box (PYEXCHANGE_* settings and litestream.yml).
SERVER_READS = (
    "/opt/pyexchangeserver",
    DEFAULT_DB,
    "/etc/pyexchangeserver/pyexchange.env",
    "/etc/pyexchangeserver/dkim/default.private",
    "/etc/pyexchangeserver/dkim/example.org.default.pem",
)


def litestream_database() -> str:
    """The ``path:`` of the database in litestream.yml."""
    listed = re.search(
        r"^\s*-\s*path:\s*(\S+)\s*$", (OPS / "litestream.yml").read_text(encoding="utf-8"), re.M
    )
    assert listed is not None
    return listed.group(1)


def service_section(path: Path) -> dict[str, str]:
    """``Key=Value`` lines of the ``[Service]`` section (a repeated key keeps its last value)."""
    values: dict[str, str] = {}
    in_service = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_service = line == "[Service]"
        elif in_service and "=" in line and not line.startswith(("#", ";")):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def size_bytes(text: str) -> int:
    """A systemd size (``512M``, ``0``, ``2G``) in bytes."""
    match = re.fullmatch(r"(\d+)([KMGT]?)", text.strip())
    assert match, f"not a systemd size: {text!r}"
    return int(match.group(1)) * {"": 1, "K": 2**10, "M": MIB, "G": GIB, "T": 2**40}[match.group(2)]


def is_under(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


# --------------------------------------------------------------------------- #
# the DMARC digest's memory cap
# --------------------------------------------------------------------------- #


def test_the_dmarc_digest_has_a_memory_cap_that_stops_a_hostile_report() -> None:
    service = service_section(OPS / "pyx-dmarc-digest.service")
    cap = size_bytes(service["MemoryMax"])
    # above the 67 MiB a normal week peaks at (with a wide margin), far below the ~1.8 GiB a flat
    # flood of small elements costs at the 50 MB limit
    assert 256 * MIB <= cap <= 1 * GIB
    # 0 means a runaway job never reaches the box's shared swap
    assert size_bytes(service["MemorySwapMax"]) <= cap
    # the default (stop) would stop the whole unit and nobody would be told; with continue only the
    # big child is killed, and the job sends its own "DMARC digest FAILED" message
    assert service["OOMPolicy"] == "continue"


# --------------------------------------------------------------------------- #
# the main unit's own sandbox
# --------------------------------------------------------------------------- #


def test_the_server_unit_keeps_what_the_server_needs() -> None:
    service = service_section(SERVER_UNIT)
    # ports 25, 465 and 587 (bind): the only capability, and an ambient one for the non-root account
    assert set(service["CapabilityBoundingSet"].split()) == {"CAP_NET_BIND_SERVICE"}
    assert service["AmbientCapabilities"] == "CAP_NET_BIND_SERVICE"
    assert service["NoNewPrivileges"] == "yes"
    assert service["PrivateTmp"] == "yes"
    assert service["ProtectSystem"] == "strict"
    # the database Litestream replicates (and the server writes) must stay writable: it is in the
    # state directory, which StateDirectory= keeps writable under ProtectSystem=strict
    assert litestream_database() == "${PYX_DB_FILE}"
    state = "/var/lib/" + service["StateDirectory"]
    assert is_under(DEFAULT_DB, state)
    # the memory caps are in sec1-memory.conf (a second copy here would override the box's values:
    # drop-ins are read in file-name order); the unit runs as its own account
    for absent in ("MemoryHigh", "MemoryMax", "MemorySwapMax"):
        assert absent not in service, absent
    assert service["User"] != "root"


def test_the_server_unit_hides_nothing_the_server_reads() -> None:
    hidden = [
        p.lstrip("-") for p in service_section(SERVER_UNIT).get("InaccessiblePaths", "").split()
    ]
    for read in SERVER_READS:
        assert not any(is_under(read, path) for path in hidden), read
    # and the writable paths are where the server writes
    writable = service_section(SERVER_UNIT)["ReadWritePaths"].split()
    assert "/etc/pyexchangeserver/dkim" in writable


def test_the_old_root_dropin_is_gone() -> None:
    assert not list(OPS.glob("*sec1-sandbox*"))


def test_install_sh_does_not_install_the_dropin(tmp_path: Path) -> None:
    dest = tmp_path / "root"
    done = subprocess.run(
        [
            "bash",
            str(INSTALL),
            "--destdir",
            str(dest),
            "--litestream-bin",
            str(fake_litestream(tmp_path / "ls")),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    systemd = dest / "etc" / "systemd" / "system"
    assert (systemd / "pyx-monitor.service").is_file()  # the install ran
    assert not (systemd / "pyexchangeserver.service.d").exists()
    assert not list(dest.rglob("*sec1-sandbox*"))


# --------------------------------------------------------------------------- #
# systemd accepts every directive
# --------------------------------------------------------------------------- #

MISTAKES = re.compile(
    r"Unknown (key|section)|Failed to parse|Invalid|outside of section|Missing '='"
)
needs_systemd_analyze = pytest.mark.skipif(
    shutil.which("systemd-analyze") is None, reason="systemd-analyze is not installed"
)


def verify_complaints(unit: Path) -> list[str]:
    """The lines ``systemd-analyze verify`` prints about a directive it does not understand."""
    done = subprocess.run(
        ["systemd-analyze", "verify", str(unit)], capture_output=True, text=True, timeout=60
    )
    return [line for line in (done.stdout + done.stderr).splitlines() if MISTAKES.search(line)]


def runnable_copy(unit: Path, tmp_path: Path) -> Path:
    """A copy of ``unit`` whose paths exist on any machine (verify checks that ExecStart does)."""
    kept = []
    for line in unit.read_text(encoding="utf-8").splitlines():
        if line.startswith("ExecStart="):
            line = "ExecStart=/bin/true"
        elif line.startswith("WorkingDirectory="):
            line = "WorkingDirectory=/"
        elif line.startswith("EnvironmentFile="):
            continue
        kept.append(line)
    copy = tmp_path / unit.name
    copy.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return copy


@needs_systemd_analyze
def test_verify_notices_a_misspelt_directive(tmp_path: Path) -> None:
    """The control for the tests below: they would pass for ever if verify ignored the file."""
    bad = tmp_path / "bad.service"
    bad.write_text("[Service]\nExecStart=/bin/true\nProtectSytem=full\n", encoding="utf-8")
    assert verify_complaints(bad)


@needs_systemd_analyze
@pytest.mark.parametrize("unit", sorted(OPS.glob("*.service")), ids=lambda u: u.name)
def test_every_unit_is_accepted_by_systemd_analyze_verify(unit: Path, tmp_path: Path) -> None:
    assert verify_complaints(runnable_copy(unit, tmp_path)) == []
