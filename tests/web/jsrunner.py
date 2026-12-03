"""Which JavaScript runtime runs the web UI's ``test_*_js.py`` tests.

A real ``node`` on ``PATH`` always wins. Failing that, a box that has ``deno`` runs the tests
through ``scripts/node-via-deno`` (a small ``node`` stand-in; test tooling only, the server never
uses it). With neither, ``NODE`` is ``None`` and the JavaScript tests skip with :data:`NO_RUNTIME`.
"""

from __future__ import annotations

import shutil
from pathlib import Path

_STAND_IN = Path(__file__).resolve().parents[2] / "scripts" / "node-via-deno"

#: The skip reason shared by every ``test_*_js.py`` file.
NO_RUNTIME = "no JavaScript runtime: install node, or deno for scripts/node-via-deno"


def _find_node() -> str | None:
    node = shutil.which("node")
    if node is not None:
        return node
    if shutil.which("deno") is not None and _STAND_IN.is_file():
        return str(_STAND_IN)
    return None


#: The ``node`` executable the tests run harnesses with, or ``None`` when there is no runtime.
NODE = _find_node()
