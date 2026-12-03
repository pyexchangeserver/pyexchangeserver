"""The Dockerfile keeps the four properties that keep root units from running checkout code.
A static read of the files; the real image
(read-only, uid, volume) is proven by scripts/docker_rehearsal.sh."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
IGNORE = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()


def test_bases_pinned_by_digest() -> None:
    froms = re.findall(r"^FROM (\S+)", DOCKERFILE, flags=re.M)
    assert froms, "no FROM"
    for image in froms:
        if image in {"build", "runtime", "uv"}:
            continue
        assert re.search(r"@sha256:[0-9a-f]{64}$", image), f"{image} is not pinned by digest"


def test_uv_comes_from_its_pinned_image() -> None:
    assert re.search(r"COPY --from=uv /uv", DOCKERFILE)
    assert "uv sync --frozen --no-dev" in DOCKERFILE


def test_runs_as_a_fixed_non_root_uid_with_baked_in_code() -> None:
    user = re.findall(r"^USER (\S+)", DOCKERFILE, flags=re.M)
    assert user and user[-1].split(":")[0] == "10001"
    assert "--no-editable" in DOCKERFILE  # the code is in the venv, not read from a checkout
    assert "chown -R root:root /app" in DOCKERFILE and "chmod -R go-w /app" in DOCKERFILE
    assert not re.search(r"chown[^\n]*10001[^\n]*/app", DOCKERFILE)  # the user owns no code


def test_one_volume_and_every_state_path_under_it() -> None:
    assert re.search(r"^VOLUME /data$", DOCKERFILE, flags=re.M)
    env = dict(re.findall(r"(PYEXCHANGE_\w+)=(\S+)", DOCKERFILE))
    for name in ("DATABASE_URL", "STATE_DIR", "DKIM_DIR"):
        assert "/data" in env[f"PYEXCHANGE_{name}"], name
    assert env["PYEXCHANGE_DEPLOYMENT"] == "docker"


def test_every_container_port_is_unprivileged() -> None:
    ports = [int(p) for p in re.findall(r"PYEXCHANGE_\w*PORT=(\d+)", DOCKERFILE)]
    exposed = [
        int(p)
        for line in re.findall(r"^EXPOSE (.+)$", DOCKERFILE, flags=re.M)
        for p in line.split()
    ]
    assert ports and exposed and all(p >= 1024 for p in ports + exposed)


def test_healthcheck_and_the_docker_socket() -> None:
    assert "HEALTHCHECK" in DOCKERFILE
    assert "docker.sock" not in DOCKERFILE


def test_dockerignore_keeps_state_and_history_out() -> None:
    for needed in (".git", ".venv", "**/*.db", "**/*.db-wal", "**/*.db-shm", "captures"):
        assert needed in IGNORE, needed


def test_image_carries_the_ops_tools_and_the_pinned_litestream() -> None:
    assert "COPY deployment/ops/pyxops /app/ops/pyxops" in DOCKERFILE
    assert re.search(
        r"^ENV[^\n]*\n?(?:[^\n]*\\\n)*[^\n]*PYTHONPATH=/app/ops", DOCKERFILE, flags=re.M
    )
    # the ops tools are copied before the pass that makes /app root-owned and read-only
    assert DOCKERFILE.index("/app/ops/pyxops") < DOCKERFILE.index("chown -R root:root /app")
    stage = re.search(r"^FROM (litestream/litestream:\S+) AS litestream$", DOCKERFILE, flags=re.M)
    assert stage, "no litestream stage"
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert f"image: {stage.group(1)}" in compose  # the SAME pinned image as the backup profile
    assert re.search(r"@sha256:[0-9a-f]{64}$", stage.group(1))
    assert (
        "COPY --from=litestream /usr/local/bin/litestream /usr/local/bin/litestream" in DOCKERFILE
    )


def test_image_has_no_boto3_and_no_bundle_tooling() -> None:
    assert "boto3" not in DOCKERFILE and "requirements-ops" not in DOCKERFILE
