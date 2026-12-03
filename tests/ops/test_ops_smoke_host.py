"""The deploy smoke test on a default systemd install: the mail host the wizard keeps in the
database is found, and the address families the operator set are the ones probed."""

from __future__ import annotations

import socket
import sqlite3
from pathlib import Path

from pyxops import checks
from pyxops.common import Completed, Settings
from pyxops.smoke import run_smoke


def _fake_run(cmd: list[str], **_kw: object) -> Completed:
    return Completed(0, "active\n", "")


def _box(tmp_path: Path, helo: str | None) -> dict[str, str]:
    """An install-server.sh box: the wizard's host is in the database, not the env file."""
    db = tmp_path / "pyexchange.db"
    con = sqlite3.connect(db)
    con.execute("create table server_setting (key text primary key, value text)")
    if helo:
        con.execute("insert into server_setting values ('HELO_NAME', ?)", (helo,))
    con.commit()
    con.close()
    env = tmp_path / "pyexchange.env"
    env.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite+pysqlite:///{db}\n", encoding="utf-8")
    return {"PYX_OPS_ENV": str(tmp_path / "none.env"), "PYX_OPS_APP_ENV_FILE": str(env)}


def test_the_public_host_falls_back_to_the_one_the_wizard_stored(tmp_path: Path) -> None:
    s = Settings.from_env(_box(tmp_path, "mail.example.org"))
    assert s.public_host == "mail.example.org"


def test_the_smoke_probes_only_the_configured_families(tmp_path: Path) -> None:
    env = {
        **_box(tmp_path, "mail.example.org"),
        "PYX_OPS_IP_FAMILIES": "v4",
        "PYX_OPS_HTTPS_PORT": "1",
    }
    s = Settings.from_env(env)

    def resolve(_host: str, fam: int) -> str | None:
        return "127.0.0.1" if fam == socket.AF_INET else None

    results = run_smoke(checks.Deps(settings=s, run=_fake_run, resolve=resolve), folders=False)
    assert not any("v6" in (r.key or "") for r in results)
    assert len(results) == 1 + 2  # the service, EWS and EAS over IPv4
