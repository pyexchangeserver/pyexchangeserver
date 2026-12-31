"""compose.yaml keeps the image's properties and says plainly what the one
volume does not hold. A text read (no YAML library is a dependency); `docker compose config` and the
real container run are the rest (scripts/docker_rehearsal.sh)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from pyxops.common import Settings

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "compose.yaml").read_text(encoding="utf-8")


def _service(name: str) -> str:
    match = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|^\S|\Z)", COMPOSE, flags=re.M | re.S)
    assert match, name
    return match.group(1)


def test_the_docker_socket_is_never_mounted() -> None:
    assert "docker.sock" not in COMPOSE
    assert "/var/run/docker" not in COMPOSE


def test_server_is_hardened_and_has_exactly_one_volume() -> None:
    assert "<<: *hardening" in _service("pyexchange")
    hardening = COMPOSE.split("services:")[0]
    for line in ("read_only: true", "cap_drop: [ALL]", "no-new-privileges:true"):
        assert line in hardening
    volumes = re.findall(r"^\s+- (\S+):(/\S+)$", _service("pyexchange"), flags=re.M)
    assert [v for v in volumes if not v[0].startswith("/")] == [("pyx-data", "/data")]
    assert "/tmp" in _service("pyexchange")  # the tmpfs
    assert '"10001:10001"' in _service("pyexchange")


def test_published_ports_map_onto_unprivileged_container_ports() -> None:
    mapping = dict(re.findall(r'- "(\d+):(\d+)"', _service("pyexchange")))
    assert set(mapping) == {"25", "587", "465", "443", "80", "8445"}
    assert all(int(c) >= 1024 for c in mapping.values())


def test_optional_components_are_profiles() -> None:
    for name in ("rspamd-init", "rspamd", "rspamd-redis", "rspamd-unbound"):
        assert "profiles: [rspamd]" in _service(name), name
    assert "profiles: [backup]" in _service("litestream")
    # Litestream shares the data volume (it must read the WAL): no second volume for it
    assert "pyx-data:/data" in _service("litestream")


def test_images_of_other_projects_are_pinned_by_digest() -> None:
    for service in ("rspamd", "rspamd-redis", "litestream"):
        assert re.search(r"image: \S+@sha256:[0-9a-f]{64}", _service(service)), service


def test_the_core_service_has_no_secrets_in_the_file() -> None:
    assert "PASSWORD:" not in _service("pyexchange")


def test_the_server_gets_the_monitors_alert_address_and_none_of_the_backups_keys() -> None:
    """The administrator enters the address once: the monitor reads secrets/monitor.env, and the
    server has it as a part of its environment. An installation without the file starts as before.
    The bucket's credentials and the backup key lie beside it and stay out of the server."""
    given = (
        "    env_file:\n"
        "      - path: ./pyexchange.env\n        required: false\n"
        "      - path: ./secrets/monitor.env\n        required: false\n"
    )
    assert given in _service("pyexchange")
    assert given in GUIDE  # (for whoever maintains a compose.yaml of their own)
    lines = [s for s in _service("pyexchange").splitlines() if not s.lstrip().startswith("#")]
    assert [s.strip() for s in lines if "secrets" in s] == ["- path: ./secrets/monitor.env"]
    monitor = Settings.from_env({"PYX_OPS_DEPLOYMENT": "docker"})
    assert monitor.ntfy_env_file == Path("/run/secrets/monitor.env")
    assert "- ./secrets:/run/secrets:ro" in _service("monitor")


def test_rspamd_init_rejects_the_old_guides_literal_password_before_hashing() -> None:
    # Compose turns $$ into $ when it hands the script to /bin/sh in the container.
    script = _service("rspamd-init").split("- |\n", 1)[1].replace("$$", "$")
    guard, separator, _ = script.partition("HASH=")
    assert separator
    for password, expected in (("", 1), ("$(openssl rand -hex 16)", 1), ("a" * 32, 0)):
        result = subprocess.run(
            ["sh", "-ec", guard], env={"PYX_RSPAMD_PASSWORD": password}, capture_output=True
        )
        assert result.returncode == expected


def test_the_one_volume_has_the_name_the_guide_uses() -> None:
    """Compose would prefix the project's name (pyexchange_pyx-data); the backup and restore
    commands of docs/install-docker.md use pyx-data, so the volume is named that, fixed."""
    text = (Path(__file__).parents[2] / "compose.yaml").read_text(encoding="utf-8")
    assert "\n  pyx-data:\n    name: pyx-data\n" in text
    guide = (Path(__file__).parents[2] / "docs" / "install-docker.md").read_text(encoding="utf-8")
    assert "docker volume inspect pyx-data" in guide and "pyexchange_pyx-data" not in guide


def test_monitor_is_a_profile_of_the_same_image_as_the_non_root_uid() -> None:
    monitor = _service("monitor")
    assert "profiles: [monitor]" in monitor and "<<: *hardening" in monitor
    assert "image: ${PYX_IMAGE:-pyexchangeserver:local}" in monitor
    assert '"10001:10001"' in monitor
    assert 'command: ["python", "-m", "pyxops.scheduler"]' in monitor
    assert "PYX_OPS_DEPLOYMENT: docker" in monitor
    assert "depends_on: [pyexchange]" in monitor
    assert re.search(r"mem_limit: \d+m", monitor)


def test_monitor_mounts_the_one_volume_the_secrets_and_the_litestream_config() -> None:
    monitor = _service("monitor")
    volumes = re.findall(r"^\s+- (\S+):(/\S+)(?: +#.*)?$", monitor, flags=re.M)
    assert ("pyx-data", "/data") in volumes
    assert ("./secrets", "/run/secrets:ro") in volumes
    assert ("./deployment/docker/litestream.yml", "/etc/litestream.yml:ro") in volumes
    assert [v for v in volumes if not v[0].startswith(".") and v[0] != "pyx-data"] == []
    assert "/tmp" in monitor  # the tmpfs
    assert "pyexchange.env" in monitor and "required: false" in monitor


def test_monitor_publishes_no_port_and_has_no_docker_socket() -> None:
    monitor = _service("monitor")
    assert "ports:" not in monitor and "docker.sock" not in monitor
    assert "privileged" not in monitor and "cap_add" not in monitor
    # the image's health check probes the server's port, which is not in this container
    assert "disable: true" in monitor


def test_header_lists_the_monitor_profile() -> None:
    assert "docker compose --profile monitor up -d" in COMPOSE.split("services:")[0]


def test_litestream_config_opens_the_control_socket_the_monitor_reads() -> None:
    config = (ROOT / "deployment/docker/litestream.yml").read_text(encoding="utf-8")
    assert re.search(r"^socket:\n  enabled: true\n  path: /data/.litestream.sock\n", config, re.M)
    assert "permissions: 0600" in config
    settings = (ROOT / "deployment/ops/pyxops/common.py").read_text(encoding="utf-8")
    assert '"litestream_socket": Path("/data/.litestream.sock")' in settings


GUIDE = (ROOT / "docs" / "install-docker.md").read_text(encoding="utf-8")


def test_the_guides_sse_c_key_recipe_makes_a_key_litestream_accepts(tmp_path: Path) -> None:
    """The recipe used to cut the base64 text to 32 characters, which decodes to 24 bytes:
    Litestream (and pyxops) need exactly 32, so a backup set up by the guide never replicated
    anything."""
    import base64

    recipe = re.search(r"`([^`]*> secrets/ssec\.key)`", GUIDE)
    assert recipe, "the guide gives a command that writes secrets/ssec.key"
    (tmp_path / "secrets").mkdir()
    subprocess.run(["sh", "-c", recipe.group(1)], cwd=tmp_path, check=True)
    text = (tmp_path / "secrets" / "ssec.key").read_text(encoding="ascii").strip()
    assert len(base64.b64decode(text, validate=True)) == 32


def test_the_guides_on_demand_backup_does_not_go_through_the_small_tmpfs() -> None:
    """The server's /tmp is a 64 MiB in-memory filesystem; the database holds all mail, so a copy
    made there fails as soon as the mailbox grows past it."""
    assert "tmpfs:\n      - /tmp:size=64m" in _service("pyexchange")
    section = GUIDE.split("**A consistent copy on demand**", 1)[1].split("**Continuous", 1)[0]
    commands = section.split("```", 2)[1]
    assert "/tmp/" not in commands
    assert "/data/.backup-copy.db" in commands
    assert "rm /data/.backup-copy.db" in commands


def test_state_backups_stay_private_and_out_of_the_checkout_and_build_context() -> None:
    section = GUIDE.split("**A consistent copy on demand**", 1)[1].split("**Continuous", 1)[0]
    commands = section.split("```", 2)[1]
    assert 'mktemp -d "$HOME/' in commands
    assert "umask 077" in commands
    assert '> "$backup_dir/pyx-state.tgz"' in commands
    assert '"$backup_dir/pyexchange.db"' in commands
    assert "src=$backup_dir,dst=/in,readonly" in GUIDE
    for archive in ("pyx-state.tgz", "pyx-state-2026-01-01.tgz"):
        subprocess.run(["git", "check-ignore", "-q", archive], cwd=ROOT, check=True)
    assert "**/pyx-state*.tgz" in (ROOT / ".dockerignore").read_text().splitlines()
