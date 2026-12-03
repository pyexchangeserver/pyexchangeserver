"""The post-deploy smoke test (and the monitor's HTTP probes, reused): the service is active, EWS
answers 405 and ActiveSync OPTIONS 200 through the public name over the configured address
families (IPv4 and IPv6 by default, ``PYX_OPS_IP_FAMILIES``), and
``pyexchange-admin check-folders`` is clean on the live database.

    python -m pyxops.smoke [--retries 12] [--delay 5] [--no-folders]

Retries because a freshly restarted server needs a few seconds before the front door stops
answering 502. Exit 0 = all green; 1 = something still failing after the last attempt.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from .alerts import Result
from .checks import Deps, check_http, check_service, ip_families
from .common import Settings, app_db_path, read_env_file, run


def check_folders_live(deps: Deps) -> Result:
    s = deps.settings
    admin = s.app_dir / ".venv" / "bin" / "pyexchange-admin"
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": os.environ.get("HOME") or str(Path.home()),
    }
    env.update(
        {k: v for k, v in read_env_file(s.app_env_file).items() if k.startswith("PYEXCHANGE_")}
    )
    db = app_db_path(s)
    if db is None:
        return Result("check-folders", False, "cannot find the database", "check-folders")
    proc = run([str(admin), "check-folders"], timeout=300, env=env, cwd=s.app_dir)
    if proc.ok:
        return Result(
            "check-folders", True, "every mailbox has its default folders", "check-folders"
        )
    out = (proc.stdout + proc.stderr).strip()
    return Result("check-folders", False, f"exit {proc.returncode}: {out[-200:]}", "check-folders")


def run_smoke(deps: Deps, *, folders: bool = True) -> list[Result]:
    results = [check_service(deps)]
    for which in ("ews", "eas"):
        for fam in ip_families(deps.settings):
            results.append(check_http(deps, which, fam))
    if folders:
        results.append(check_folders_live(deps))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyxops.smoke")
    parser.add_argument("--retries", type=int, default=12)
    parser.add_argument("--delay", type=float, default=5.0)
    parser.add_argument("--no-folders", action="store_true")
    args = parser.parse_args(argv)
    deps = Deps(settings=Settings.from_env())
    results: list[Result] = []
    for attempt in range(1, max(args.retries, 1) + 1):
        results = run_smoke(deps, folders=not args.no_folders)
        if all(r.ok for r in results):
            break
        if attempt < args.retries:
            time.sleep(args.delay)
    for r in results:
        print(f"{'ok  ' if r.ok else 'FAIL'} {r.label or r.key}: {r.detail}")
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
