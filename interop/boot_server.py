"""Boot the server for an Interop-TestSuites run and leave it serving.

Where ``scripts/windows_smoke.py`` boots, probes, and tears down, this helper
is the SUT bring-up for the Phase-4 Interop harnesses (see
``.github/workflows/interop-msascmd.yml``,
``.github/workflows/interop-eas-small.yml``,
``.github/workflows/interop-eas-mail-pim.yml``,
and ``.github/workflows/interop-ews.yml``):
it provisions the union of the mailboxes named in ``interop/ptfconfig`` for
the MS-ASCMD workflow, the EAS-small workflow (MS-ASHTTP, MS-ASPROV, MS-ASNOTE,
MS-ASCNTC), the EAS mail/PIM workflow (MS-ASEMAIL, MS-ASCAL, MS-ASAIRS,
MS-ASTASK), and the EWS workflow (MS-OXWSATT, MS-OXWSCONT, MS-OXWSCORE,
MS-OXWSTASK, MS-OXWSMSG), mints a throwaway trustme TLS certificate, boots the
real server as a subprocess on ``https://localhost:8443``, verifies the EAS
OPTIONS handshake, and then *exits with the server still running* so later
workflow steps (the .NET test suites) can talk to it. State lands in
``--work-dir``:

* ``server.pid`` — for a later ``Stop-Process`` step,
* ``server.log`` — uploaded as a CI artifact,
* ``interop.db`` / ``*.pem`` — the SQLite store and TLS material.

It reuses windows_smoke's helpers (certificates, environment, boot polling,
the OPTIONS probe) rather than duplicating them; run from the repo root:

    uv run python interop/boot_server.py --work-dir C:\\interop-sut
"""

from __future__ import annotations

import argparse
import ssl
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import windows_smoke as smoke  # noqa: E402

#: The union of the mailboxes named across the interop workflows' ptfconfig
#: overrides: MS-ASCMD (User1..4, 7..9) for interop-msascmd.yml; MS-ASHTTP
#: (User1..4), MS-ASPROV (User1..3), MS-ASNOTE (its singular UserName), and
#: MS-ASCNTC (User1..2) for interop-eas-small.yml; MS-ASEMAIL (User1..5),
#: MS-ASCAL (Organizer + Attendee), MS-ASAIRS (User1..2), and MS-ASTASK (its
#: singular UserName) for interop-eas-mail-pim.yml; and MS-OXWSATT (User01),
#: MS-OXWSCONT (User01), MS-OXWSCORE (User01..02), MS-OXWSFOLD (User01..02),
#: MS-OXWSTASK (User01), MS-OXWSMSG (User01..03), MS-OXWSSYNC (User01..02) and
#: MS-OXWSMTGS (Organizer/Attendee/Delegate = User01..03) for interop-ews.yml.
#: Every ptfconfig carries bare
#: local parts plus
#: Domain=pyexchange.test: the suites log in as "pyexchange.test\\<name>" (auth
#: folds that to the primary address) and compose mail addresses as name@domain,
#: which must equal these provisioned primaries. MS-ASEMAIL/MS-ASAIRS are
#: build-only in interop-eas-mail-pim.yml today; their users are provisioned so the
#: union is run-ready once their server work lands. (MS-OXWSSYNC's cleanup once
#: died in CleanupMailBox on a `searchfolders` folder our store lacked; the
#: store-level Search Folders root added 2026-07-11 cleared that and it now runs 8
#: cases.)
#: The MS-OXWSMTGS room mailbox (MSOXWSMTGS_Room01, the suite's RoomName) IS
#: provisioned — as a *resource* mailbox (``--mailbox-type Room``), so a meeting
#: that schedules it books the room and the room replies ACCEPTED (auto-accept;
#: see :func:`pyexchangeserver.meetings.auto_accept_resource`). See TEST_ROOMS
#: below. (Other EWS mail-suite room mailboxes — e.g. MSOXWSMSG_Room01 — are
#: still NOT provisioned: their suites do not exercise resource booking.)
#: The EWS names use the msoxws<suite> prefix; the suite adapters read them under
#: assorted property names (UserName/UserPassword for ATT/TASK, ContactUserName
#: for CONT, Sender/Recipient1/Recipient2 for MSG, Organizer/Attendee/Delegate
#: for MTGS) — see interop/ptfconfig/ews/.
#: Keep in sync with ALL interop/ptfconfig/**/*_TestSuite.deployment.ptfconfig files.
TEST_USERS: tuple[str, ...] = (
    tuple(f"msascmd_user{n:02d}@pyexchange.test" for n in (1, 2, 3, 4, 7, 8, 9))
    + tuple(f"msashttp_user{n:02d}@pyexchange.test" for n in (1, 2, 3, 4))
    + tuple(f"msasprov_user{n:02d}@pyexchange.test" for n in (1, 2, 3))
    + tuple(f"msasnote_user{n:02d}@pyexchange.test" for n in (1,))
    + tuple(f"msascntc_user{n:02d}@pyexchange.test" for n in (1, 2))
    + tuple(f"msasemail_user{n:02d}@pyexchange.test" for n in (1, 2, 3, 4, 5))
    + tuple(f"msascal_user{n:02d}@pyexchange.test" for n in (1, 2))
    + tuple(f"msasairs_user{n:02d}@pyexchange.test" for n in (1, 2))
    + tuple(f"msastask_user{n:02d}@pyexchange.test" for n in (1,))
    + tuple(f"msoxwsatt_user{n:02d}@pyexchange.test" for n in (1,))
    + tuple(f"msoxwscont_user{n:02d}@pyexchange.test" for n in (1,))
    + tuple(f"msoxwscore_user{n:02d}@pyexchange.test" for n in (1, 2))
    + tuple(f"msoxwsfold_user{n:02d}@pyexchange.test" for n in (1, 2))
    + tuple(f"msoxwstask_user{n:02d}@pyexchange.test" for n in (1,))
    + tuple(f"msoxwsmsg_user{n:02d}@pyexchange.test" for n in (1, 2, 3))
    + tuple(f"msoxwssync_user{n:02d}@pyexchange.test" for n in (1, 2))
    + tuple(f"msoxwsmtgs_user{n:02d}@pyexchange.test" for n in (1, 2, 3))
)
TEST_PASSWORD = "Password01!"

#: Resource (Room) mailboxes — provisioned with ``--mailbox-type Room`` so they
#: auto-accept meeting invites. MS-OXWSMTGS names its room ``RoomName`` in
#: MS-OXWSMTGS_TestSuite.deployment.ptfconfig (msoxwsmtgs_room01).
TEST_ROOMS: tuple[str, ...] = ("msoxwsmtgs_room01@pyexchange.test",)


def _add_user(env: dict[str, str], address: str, *, mailbox_type: str = "User") -> None:
    admin = smoke._command("pyexchange-admin", "pyexchangeserver.admin.cli")
    command = [
        *admin,
        "add-user",
        address,
        "--password",
        TEST_PASSWORD,
        "--display-name",
        address.split("@", 1)[0],
        "--mailbox-type",
        mailbox_type,
    ]
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise smoke.SmokeError(
            f"pyexchange-admin add-user {address} failed ({result.returncode}):\n"
            f"{result.stdout}{result.stderr}"
        )
    print(f"provisioned {address} ({mailbox_type})")


def _provision_users(env: dict[str, str]) -> None:
    for address in TEST_USERS:
        _add_user(env, address)
    for address in TEST_ROOMS:
        _add_user(env, address, mailbox_type="Room")


def _boot(work: Path) -> int:
    ca_pem, cert_pem, key_pem = smoke._write_certificates(work)
    db_path = work / "interop.db"
    env = smoke._server_env(f"sqlite+pysqlite:///{db_path.as_posix()}", cert_pem, key_pem)
    _provision_users(env)

    ctx = ssl.create_default_context(cafile=str(ca_pem))
    log_path = work / "server.log"
    with log_path.open("wb") as log:
        # DEVNULL stdin + a new process group so the server owns no handle of
        # the CI step's console and cleanly outlives this bootstrap process.
        server = subprocess.Popen(
            smoke._command("pyexchange", "pyexchangeserver"),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    try:
        smoke._wait_for_tls(server, ctx, log_path)
        detail = smoke.probe_eas_options(ctx)
    except Exception:
        smoke._terminate(server)
        raise
    (work / "server.pid").write_text(str(server.pid), encoding="ascii")
    print(f"PASS  EAS OPTIONS: {detail}")
    print(f"server left running on {smoke.BASE_URL} (pid {server.pid}); log: {log_path}")
    return server.pid


def main() -> int:
    parser = argparse.ArgumentParser(description="boot the server for an interop run")
    parser.add_argument(
        "--work-dir",
        required=True,
        type=Path,
        help="directory for the database, TLS material, server.pid, and server.log",
    )
    args = parser.parse_args()
    work: Path = args.work_dir
    work.mkdir(parents=True, exist_ok=True)
    try:
        _boot(work)
    except (smoke.SmokeError, smoke.ProbeError) as exc:
        print(f"FATAL: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
