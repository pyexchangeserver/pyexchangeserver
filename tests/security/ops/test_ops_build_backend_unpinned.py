"""Deploy builds the project with an unpinned, unhashed build tool fetched as root.

Attacker: none of models 1-5 can use it directly; it needs a malicious release of ``hatchling`` (or
one of its dependencies: packaging, pathspec, pluggy, trove-classifiers) on PyPI at the moment of a
deploy that rebuilds the project.

``pyproject.toml`` declares ``[build-system] requires = ["hatchling"]``. ``uv.lock`` pins and hashes
all 61 runtime and development packages (which is what ``uv sync --frozen`` in
``deployment/ops/lib.sh:sync_deps`` installs, as root), but not the build backend: uv resolves it
fresh in an isolated environment every time it has to (re)build the project, i.e. whenever
``pyproject.toml`` changed. The uv cache on the box already holds two different versions
(``archive-v0/*/hatchling-1.31.0.dist-info`` and ``hatchling-1.32.4.dist-info``), so the version
that builds the code that runs as root has drifted between deploys. That build runs arbitrary
backend code as root.

Secure behaviour asserted here: the build backend is pinned to an exact version, either in
``[build-system] requires`` (``hatchling==X.Y.Z``) or by
``[tool.uv] build-constraint-dependencies``.
(Hash-pinning the build environment is not offered by uv today; an exact pin removes the drift and
makes a new malicious release harmless until someone bumps the pin on purpose.)
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[3] / "pyproject.toml"
NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _name(requirement: str) -> str:
    match = NAME.match(requirement)
    assert match, requirement
    return match.group(1).lower().replace("_", "-")


def _exactly_pinned(requirement: str) -> bool:
    return bool(re.search(r"(?:==|===)\s*[0-9][^,;\s]*\s*(?:;.*)?$", requirement)) and "*" not in (
        requirement
    )


def test_ops11_the_build_backend_is_pinned_to_an_exact_version() -> None:
    config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    requires = config["build-system"]["requires"]
    constraints = config.get("tool", {}).get("uv", {}).get("build-constraint-dependencies", [])
    pinned_by_constraint = {_name(c) for c in constraints if _exactly_pinned(c)}
    loose = [r for r in requires if not _exactly_pinned(r) and _name(r) not in pinned_by_constraint]
    assert not loose, (
        f"pyproject.toml builds with {requires} and pins nothing: {loose} resolve to whatever PyPI "
        f"serves at deploy time (the uv cache already holds hatchling 1.31.0 and 1.32.4), and the "
        f"build runs as root; pin an exact version, e.g. 'hatchling==1.32.4'"
    )
