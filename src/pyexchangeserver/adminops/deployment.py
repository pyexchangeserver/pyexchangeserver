"""How this process is deployed: the words the admin panels use for "do it by hand".

On the live box and on a ``install-server.sh`` machine the server is a systemd unit and a root
helper (``pyx-admin-helper``) restarts it; the panels' "helper absent" text then shows ``systemctl``
and ``journalctl`` lines. In the container image (``PYEXCHANGE_DEPLOYMENT=docker``) there is no
helper and no systemd: the same text shows ``docker compose`` lines, and the safe apply restarts the
server itself (:mod:`.selfrestart`).

The mode is process-wide state set once by :func:`configure` (``__main__`` and the admin routes
call it with the running :class:`~.config.Config`), so the many small texts that name a command do
not each have to be handed a config.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..config import Config

#: the compose service the image runs as (compose.yaml)
SERVICE = "pyexchange"


@dataclass(frozen=True)
class _Mode:
    docker: bool = False
    self_restart: bool = False
    state_dir: Path | None = None


_MODE = _Mode()


def configure(config: Config) -> None:
    global _MODE  # noqa: PLW0603 - process-wide, set at start (like dkim.ACTIVE)
    _MODE = _Mode(config.in_docker, config.self_restart, config.state_dir)


def in_docker() -> bool:
    return _MODE.docker


def self_restart_enabled() -> bool:
    """The server may restart itself for a safe apply (needs a state directory for its marker)."""
    return _MODE.self_restart and _MODE.state_dir is not None


def state_dir() -> Path | None:
    return _MODE.state_dir


# ---- the words ----------------------------------------------------------------------------

HELPER_ABSENT = (
    "The helper that does privileged work on this machine is not running, so this cannot be done "
    "from here."
)
DOCKER_NO_HELPER = (
    "This server runs in a container, which has no helper for privileged work on the host. "
    "Change the container from the host with the docker commands shown, or use the settings that "
    "restart the server by itself."
)


def absent_words() -> str:
    return DOCKER_NO_HELPER if _MODE.docker else HELPER_ABSENT


def restart_command() -> str:
    return (
        f"docker compose restart {SERVICE}"
        if _MODE.docker
        else "sudo systemctl restart pyexchangeserver"
    )


def revert_commands() -> tuple[str, ...]:
    """Put the settings back by hand: while the server runs, and when it will not start."""
    if _MODE.docker:
        return (
            f"docker compose exec {SERVICE} pyexchange-admin settings-revert",
            f"docker compose run --rm --no-deps {SERVICE} pyexchange-admin settings-revert",
        )
    return ("pyexchange-admin settings-revert",)


def logs_command(unit: str, level: str, lines: int) -> str:
    if _MODE.docker:
        return f"docker compose logs --tail {lines} {SERVICE}"
    return f"journalctl -u {unit} -p {level} -n {lines} --no-pager"


def rspamd_command(checkout: str = "/opt/pyexchangeserver") -> str:
    if _MODE.docker:
        return "docker compose --profile rspamd up -d"
    return f"sudo bash {checkout}/deployment/rspamd/run_rspamd_docker.sh"


def monitor_command() -> str:
    if _MODE.docker:
        return "docker compose --profile monitor up -d"
    return "sudo systemctl enable --now pyx-monitor.timer"


def alerts_command() -> str:
    """How the address of the alerts is entered by hand. A container has it in its environment,
    which ``up`` makes anew from the file; a restart does not."""
    if _MODE.docker:
        return (
            "mkdir -p -m 700 secrets\n"
            "printf '\\nPYX_NTFY_URL=https://ntfy.sh/YOUR-TOPIC\\n' >> secrets/monitor.env\n"
            "docker compose up -d"
        )
    return (
        "Put the ntfy server and topic in /etc/pyexchangeserver/backup/ntfy.env "
        "(docs/operations.md)."
    )


def backup_command() -> str:
    if _MODE.docker:
        return "docker compose --profile backup up -d"
    return "See deployment/ops/litestream.yml and docs/operations.md (Backups)."
