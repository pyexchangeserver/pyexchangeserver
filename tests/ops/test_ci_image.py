"""CI tests what ships: its jobs run in the image the Dockerfile's runtime stage is, with the uv
that the Dockerfile copies. A static read of the two files, so that bumping one without the other
(a new digest in the Dockerfile and the old one still in the workflow) fails here."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
JOBS = ("lint", "tests", "coverage")


def _job(name: str) -> str:
    """The text of one job of ci.yml (the workflow has no YAML library to read it with)."""
    found = re.search(rf"^  {name}:\n(.*?)(?=^  \w+:\n|\Z)", CI, flags=re.M | re.S)
    assert found, name
    return found.group(1)


def _runtime_image() -> str:
    found = re.search(r"^FROM (\S+) AS runtime$", DOCKERFILE, flags=re.M)
    assert found, "the Dockerfile has no runtime stage"
    return found.group(1)


def test_the_ci_jobs_run_in_the_image_the_server_ships_on() -> None:
    image = _runtime_image()
    assert re.search(r"@sha256:[0-9a-f]{64}$", image)
    for name in JOBS:
        assert re.search(rf"^    container: {re.escape(image)}$", _job(name), flags=re.M), name


def test_the_ci_uv_is_the_dockerfiles_uv() -> None:
    found = re.search(
        r"^FROM ghcr\.io/astral-sh/uv:(\S+?)@sha256:\w+ AS uv$", DOCKERFILE, flags=re.M
    )
    assert found, "the Dockerfile has no pinned uv stage"
    for name in JOBS:
        assert re.search(
            rf'^          version: "{re.escape(found.group(1))}"$', _job(name), flags=re.M
        ), name


def test_uv_uses_the_images_python_and_downloads_none() -> None:
    assert re.search(r"^  UV_PYTHON: /usr/local/bin/python$", CI, flags=re.M)
    assert re.search(r"^  UV_PYTHON_DOWNLOADS: never$", CI, flags=re.M)
