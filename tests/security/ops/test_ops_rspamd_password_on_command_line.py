"""The rspamd setup script puts the controller password on a visible command line.

Attacker: a local unprivileged process (model 5), while ``deployment/rspamd/run_rspamd_docker.sh``
runs (the owner runs it to (re)create the rspamd containers; it is idempotent and re-run on every
rspamd change). ``/proc`` on the box is mounted without ``hidepid``, so every account can read
``/proc/<pid>/cmdline`` of every process.

Line 35 hashes the controller password with
``docker run --rm rspamd/rspamd:4.2.0 rspamadm pw -p "$(cat "$SECRET")"``: the plaintext is an
argument of the ``docker`` client process and, a moment later, of the ``rspamadm`` process inside
the container, which the host's ``/proc`` lists too. The same password is
``PYEXCHANGE_RSPAMD_PASSWORD``: it lets whoever reads it teach the spam filter that spam is good
mail and read the controller's history of recent senders, recipients and subjects.

Secure behaviour asserted here: the password never appears in the arguments of any ``docker``
invocation the script makes. (What happens inside the container after the fix, where ``rspamadm``
still receives it, cannot be seen from the host side of a test; reading it from a mounted file in
a single ``sh -c`` shrinks that exposure to the lifetime of the ``rspamadm`` call.)

The script hard-codes ``/etc/rspamd-docker`` and ``/etc/pyexchangeserver/...``, so the test runs a
copy whose three path assignments point into ``tmp_path``, with a stand-in ``docker`` first on
``PATH`` that only records its arguments. Nothing touches the box, Docker or the real secret.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / "deployment" / "rspamd" / "run_rspamd_docker.sh"
#: Stands in for the contents of ``/etc/pyexchangeserver/rspamd-controller.password``.
SENTINEL = "SENTINEL-controller-secret-0123456789abcdef"

FAKE_DOCKER = """#!/bin/sh
# records every invocation (arguments separated by 0x1f), prints a hash for the rspamadm call
{ printf 'docker'; for a in "$@"; do printf '\\037%s' "$a"; done; printf '\\n'; } >> "$DOCKER_LOG"
case "$*" in
  *rspamadm*) echo '$2$fakehashfakehashfakehashfakehash' ;;
esac
exit 0
"""


def _isolated_copy(tmp_path: Path) -> Path:
    """The script with CONF, SECRET and ENV_FILE redirected into ``tmp_path``."""
    text = SCRIPT.read_text(encoding="utf-8")
    targets = {
        "CONF": tmp_path / "etc-rspamd-docker",
        "SECRET": tmp_path / "etc-pyx" / "rspamd-controller.password",
        "ENV_FILE": tmp_path / "etc-pyx" / "pyexchange.env",
    }
    for name, value in targets.items():
        text, count = re.subn(rf'^{name}="[^"]*"', f'{name}="{value}"', text, count=1, flags=re.M)
        assert count == 1, f"harness: cannot redirect {name} in {SCRIPT.name}"
    for line in text.splitlines():
        code = line.strip()
        if not code.startswith("#"):
            assert "/etc/rspamd-docker" not in code and "/etc/pyexchangeserver" not in code, (
                f"harness: the copy still points at the box: {code}"
            )
    copy = tmp_path / "run_rspamd_docker.sh"
    copy.write_text(text, encoding="utf-8")
    secret = targets["SECRET"]
    secret.parent.mkdir()
    secret.write_text(SENTINEL + "\n", encoding="utf-8")
    secret.chmod(0o600)
    return copy


def test_ops10_the_controller_password_is_never_an_argument_of_a_docker_command(
    tmp_path: Path,
) -> None:
    script = _isolated_copy(tmp_path)
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    (fakebin / "docker").write_text(FAKE_DOCKER, encoding="utf-8")
    (fakebin / "docker").chmod(0o755)
    log = tmp_path / "docker.log"
    env = {
        "PATH": f"{fakebin}:{os.environ['PATH']}",
        "DOCKER_LOG": str(log),
        "HOME": str(tmp_path),
    }
    proc = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=60, cwd=tmp_path
    )
    assert proc.returncode == 0, proc.stderr
    calls = log.read_text(encoding="utf-8")
    assert calls.count("docker") > 3, f"harness: the script barely called docker:\n{calls}"
    leaked = [
        line.replace(SENTINEL, "<the controller password>")
        for line in calls.splitlines()
        if SENTINEL in line
    ]
    assert not leaked, (
        "the controller password is an argument of a docker command, visible to every local "
        "account in /proc/<pid>/cmdline while it runs:\n  "
        + "\n  ".join(entry.replace("\x1f", " ") for entry in leaked)
    )
