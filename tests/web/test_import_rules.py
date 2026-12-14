"""What ``web/`` may import, and who may import ``web/``."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "pyexchangeserver"
WEB = SRC / "web"

#: What ``web/`` may import (``config`` too: ``build_web_app`` takes the ``Config``). Dotted paths
#: below the package; a prefix allows everything beneath it. From the EAS package only
#: ``eas.notify`` (the shared notification bus) and the CONSTANTS of ``eas.dataclasses`` (see
#: :data:`CONSTANT_NAME`); nothing from ``ews`` (the web UI is not tied to EAS or EWS).
ALLOWED = (
    "store",
    "adminops",
    "content",
    "meetings",
    "meetinganswers",
    "appointments",
    "compose",
    "delivery",
    "occurrences",
    "oof",
    "replystate",
    "taskstate",
    "outgoing",
    # the send-identity gate as a decision over plain facts, shared by every path that sends (its
    # docstring: "EAS, EWS, the web, SMTP"); it imports only ``store`` and ``content``. The web's
    # Send reads who the caller is before its transaction and gates the message with that.
    "sendidentity",
    # what a delivery's rules recorded as pending sends, and how they are composed after the
    # commit (shared by every caller of a delivery): the web's Send takes them out of its commit
    # in its outcome and composes them once the write has returned. It imports only ``store``,
    # ``config`` and ``smtp.submission``, which are on this list, and the rule engine, lazily, as
    # ``delivery`` does.
    "pendingsend",
    # a message held until its time (send later): the web's compose schedules it and its Scheduled
    # page lists and cancels it, and the relay releases it. It imports only shared modules
    # (``outgoing``, ``sendidentity``, ``store``, ``smtp.submission``), nothing of the web.
    "scheduledsend",
    "rspamd",
    # the inbox-rules editor's model, change summary, safeguards and the lowering of conditions
    # (the web's Settings > Rules and the EWS write path share them). ``rules.editor`` imports
    # ``store`` and the rules' own ``lowering`` (ElementTree only: it imports nothing from
    # ``ews``) and ``safeguards`` (``store``, ``content``); ``rules.changes`` imports
    # ``store`` and, lazily, ``adminops``. ``rules.engine`` (which does import ``ews``) is reached
    # by the editor lazily and never by the web itself.
    "rules.editor",
    "rules.changes",
    "rules.safeguards",
    "rules.lowering",
    "itemactions",
    "folderactions",
    "freebusy",
    "contactfields",
    "smtp.submission",
    # the trusted-forwarder rules as pure functions over plain values (the provider table and the
    # per-user limit the Settings > Forwarded mail page checks an address against); it imports
    # only ``content`` and ``mailaddr``, no I/O. ``mailaddr`` spells addresses and domains.
    "smtp.forwarders",
    "mailaddr",
    "httpguard",
    "authlimit",
    "security",
    "accesslog",
    "config",
    "eas.notify",
    "eas.dataclasses",
    "web",
)

#: Protocol code the web must never import: all of ``ews``, the EAS commands, the EAS password
#: check (``eas.auth``: its verified-credential cache would outlive a password change) and the
#: wire format. ``*.transport`` is refused wherever it is.
FORBIDDEN = (
    "ews",
    "eas.commands",
    "eas.auth",
    "eas.wbxml",
)

#: What may be imported from ``eas.dataclasses``: a constant (the stored-key names, the shared
#: vocabulary), never a function or a class.
CONSTANT_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
DATACLASSES = "eas.dataclasses"


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + ".")


def imported_modules(source: str, module: str) -> set[str]:
    """Every module a source file imports DIRECTLY, as a dotted path (relative imports resolved
    against ``module``, the file's own dotted name; names imported from a package count as
    submodules: ``from pyexchangeserver.eas import notify`` is ``pyexchangeserver.eas.notify``)."""
    package = module.rsplit(".", 1)[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base_parts = package.split(".")
                base_parts = base_parts[: len(base_parts) - (node.level - 1)]
                base = ".".join([*base_parts, *([node.module] if node.module else [])])
            else:
                base = node.module or ""
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return found


def internal(modules: set[str]) -> set[str]:
    """The ``pyexchangeserver`` modules among ``modules``, relative to the package."""
    return {
        m.removeprefix("pyexchangeserver.") for m in modules if m.startswith("pyexchangeserver.")
    }


def dataclass_import_problems(source: str, module: str) -> list[str]:
    """Anything taken from ``eas.dataclasses`` that is not a constant by name."""
    package = module.rsplit(".", 1)[0]
    problems: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            problems += [
                f"{alias.name}: import the constants by name"
                for alias in node.names
                if _under(alias.name.removeprefix("pyexchangeserver."), DATACLASSES)
            ]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")[: len(package.split(".")) - (node.level - 1)]
                base = ".".join([*parts, *([node.module] if node.module else [])])
            else:
                base = node.module or ""
            if _under(base.removeprefix("pyexchangeserver."), DATACLASSES):
                problems += [
                    f"{base}.{alias.name}: only constants may be imported from {DATACLASSES}"
                    for alias in node.names
                    if not CONSTANT_NAME.fullmatch(alias.name)
                ]
    return problems


def violations(source: str, module: str) -> list[str]:
    problems: list[str] = dataclass_import_problems(source, module)
    for path in sorted(internal(imported_modules(source, module))):
        if any(_under(path, bad) for bad in FORBIDDEN) or path.endswith(".transport"):
            problems.append(f"{path}: forbidden protocol code")
        elif not any(_under(path, ok) for ok in ALLOWED) and not any(
            _under(allowed, path) for allowed in ALLOWED
        ):
            problems.append(f"{path}: not on the allowed list")
    return problems


def web_files() -> list[Path]:
    return sorted(WEB.rglob("*.py"))


def _module_name(path: Path) -> str:
    parts = path.relative_to(SRC.parent).with_suffix("").parts
    return ".".join(parts)


def test_there_are_web_modules_to_check() -> None:
    assert len(web_files()) >= 15


@pytest.mark.parametrize("path", web_files(), ids=lambda p: str(p.relative_to(SRC)))
def test_web_imports_only_what_the_spec_allows(path: Path) -> None:
    assert violations(path.read_text(encoding="utf-8"), _module_name(path)) == []


# -- the checker itself ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "from pyexchangeserver.eas.commands.sync import handle",
        "from ....eas.commands import sync",
        "import pyexchangeserver.ews.operations.getitem",
        "from pyexchangeserver.ews.operations import getitem",
        "from pyexchangeserver.eas.transport import build_eas_app",
        "from pyexchangeserver.ews.transport import add_ews_routes",
        "from pyexchangeserver.eas import wbxml",
        "from pyexchangeserver.ews.soap import parse",
        "from pyexchangeserver.ews.serializers import x",
        "from pyexchangeserver.ews.occurrences import x",
        "from pyexchangeserver.smtp.outbound import OutboundRelay",
        "from pyexchangeserver.eas.auth import AuthCache",
        "from pyexchangeserver.eas.auth import authenticate",
        "import pyexchangeserver.admin.cli",
        # nothing at all from ews, however harmless it looks
        "from pyexchangeserver.ews.fieldmaps import effective_contact_names",
        "from pyexchangeserver.ews import fieldmaps",
        "from pyexchangeserver.ews.ids import something",
        "import pyexchangeserver.ews",
        "from ....ews.fieldmaps import contact_display_name",
        # from eas.dataclasses only constants, never functions or classes
        "from pyexchangeserver.eas.dataclasses.tasks import advance_on_completion",
        "from pyexchangeserver.eas.dataclasses.tasks import COMPLETE_KEY, advance_on_completion",
        "from pyexchangeserver.eas.dataclasses import tasks",
        "from pyexchangeserver.eas.dataclasses.calendar import CalendarClass",
        "from ....eas.dataclasses.email import EmailClass",
        "import pyexchangeserver.eas.dataclasses.tasks",
        # not on the spec's list
        "from pyexchangeserver import sending",
        "from pyexchangeserver.eas.dataclasses.tasks import *",
    ],
)
def test_the_checker_flags_forbidden_and_unlisted_imports(line: str) -> None:
    assert violations(line, "pyexchangeserver.web.apps.mail.views"), line


@pytest.mark.parametrize(
    "line",
    [
        "from pyexchangeserver.store import service",
        "from ....store.service import create_item",
        "from pyexchangeserver.eas.notify import NotificationBus",
        "from pyexchangeserver.eas.dataclasses.tasks import COMPLETE_KEY, RECURRENCE_KEY",
        "from ....eas.dataclasses.email import FLAG_KEY",
        "from pyexchangeserver.smtp.submission import enforce_send_identity",
        "from pyexchangeserver import compose, meetings",
        "from ..core import dbwork",
        "import aiohttp, htpy, nh3",
    ],
)
def test_the_checker_accepts_what_the_spec_allows(line: str) -> None:
    assert violations(line, "pyexchangeserver.web.apps.mail.views") == [], line


def test_a_relative_import_is_resolved_from_the_file_it_is_in() -> None:
    assert imported_modules("from . import x", "pyexchangeserver.web.core.app") >= {
        "pyexchangeserver.web.core.x"
    }
    assert imported_modules("from .. import x", "pyexchangeserver.web.core.app") >= {
        "pyexchangeserver.web.x"
    }
    assert imported_modules("from ...eas import notify", "pyexchangeserver.web.core.app") >= {
        "pyexchangeserver.eas.notify"
    }


# -- who imports web ---------------------------------------------------------------------------


#: The first-run wizard (``setup/``) is built from the web's pieces (the layout shell,
#: the security headers, the DNS matrix, the two-step helpers) and is itself reached only through a
#: lazy import in ``__main__``. Nothing else outside ``web/`` may import it or the web.
SETUP_PREFIX = "setup/"


def test_nothing_outside_web_imports_web_except_main_and_only_lazily() -> None:
    importers: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if WEB in path.parents:
            continue
        module = _module_name(path)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                imported_modules(ast.unparse(node), module)
                if isinstance(node, ast.Import | ast.ImportFrom)
                else set()
            )
            if any(
                n == "pyexchangeserver.web" or n.startswith("pyexchangeserver.web.") for n in names
            ):
                importers.append(path.relative_to(SRC).as_posix())
    assert {i for i in importers if not i.startswith(SETUP_PREFIX)} == {"__main__.py"}
    main = ast.parse((SRC / "__main__.py").read_text(encoding="utf-8"))
    for node in main.body:  # module level: no web import, and no import of the wizard either
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = imported_modules(ast.unparse(node), "pyexchangeserver.__main__")
            assert not any(n.startswith("pyexchangeserver.web") for n in names)
            assert not any(n.startswith("pyexchangeserver.setup") for n in names)
