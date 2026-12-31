"""Every write the web layer offers has a parity test.

Option (b) -- a typed layer of the web's own over the shared store -- is kept honest by parity
tests: the same change made through the web function and through EWS or EAS from the same start,
the stored results compared (``tests/web/**/test_*parity*.py``). This file fails when a write
function exists that no parity test calls, so a new write cannot be added without one.

The rule (stated here so the list below can be checked, not trusted):

* the **write modules** are the ones named in :data:`WRITE_MODULES` (every ``apps/*/model.py``,
  plus the other modules the lanes added that change the store);
* a **write function** is a module-level public function (no leading underscore, defined in that
  module) whose first parameter is ``session`` -- the one convention every store-touching function
  of ``web/apps`` follows -- and that is not in :data:`READS`, the explicit, commented list of
  functions that only read;
* it is **exercised** when some parity test file imports its module and refers to it by name
  (``m.create_note(...)`` or ``from ... import create_note``).

A second test keeps :data:`WRITE_MODULES` complete: any other module under ``web/apps`` with such a
function must be listed in :data:`ROUTE_AND_READ_MODULES` with the reason it is not a write module.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
from pathlib import Path

import pytest

from pyexchangeserver.web import apps as apps_package

APPS = "pyexchangeserver.web.apps"
TESTS_WEB = Path(__file__).parent

WRITE_MODULES = (
    "calendar.model",
    "calendar.writes",
    "calendar.calendars",
    "calendar.answers",
    "contacts.model",
    "mail.model",
    "mail.actions",
    "mail.drafts",
    "mail.settings_model",
    "notes.model",
    "reminders.model",
)

#: Modules with session-taking functions that are not write modules, and why.
ROUTE_AND_READ_MODULES = {
    "mail.routes": "route helpers: loads for the pages, and `remember_sender`, a thin wrapper "
    "over mail.model.allow_remote_for (a web preference, see WEB_OWN_STATE)",
    "mail.actions_routes": "`perform` only dispatches to mail.actions (each action is covered)",
    "settings.model": "the signed-in browsers list: a read of the web's own session table",
    "settings.password": "the account's own password hash: account security, not "
    "mailbox data; EWS and EAS cannot change it; pinned by tests/web/admin/test_password_change.py",
    "settings.two_step": "the account's own two-step secret and recovery codes: account security, "
    "not mailbox data; EWS and EAS cannot change them; pinned by tests/web/admin",
    "admin.admins_model": "server administration (roles), not mailbox data: no EWS/EAS "
    "counterpart; each function is one audited adminops.roles call (docstring write table)",
    "admin.domains_model": "server administration (domains, DKIM keys), not mailbox data: no "
    "EWS/EAS counterpart; audited adminops.dkim calls (docstring write table)",
    "admin.model": "the admin elevation window on the web session and the audit log read: no "
    "EWS/EAS counterpart (docstring write table)",
    "admin.users_model": "server administration (accounts, aliases), not mailbox data: no "
    "EWS/EAS counterpart; audited adminops calls (docstring write table)",
    "admin.settings_panel": "server settings (`server_setting`), not mailbox data: validated and "
    "audited by adminops.settings; pinned by tests/web/admin/test_settings_panel.py",
    "admin.user_access": "devices, sync state, web sign-ins and two-step of ANOTHER account, "
    "through adminops.access (audited); no EWS/EAS counterpart",
    "mail.rules_model": "the rules editor's writers: each delegates to rules.editor (the lowering "
    "EWS UpdateInboxRules uses), rules.safeguards and rules.changes; that the stored rule is the "
    "same as EWS's is pinned by tests/rules/test_rules_editor.py (docstring write table)",
    "mail.warm": "the keep-warm task's reads: `read_inbox_page` is what `GET /mail` reads, thrown "
    "away; it writes nothing (pinned by tests/web/test_warm.py)",
    "mail.scheduled": "Send later's writers: `schedule_draft` and `cancel_scheduled` are one call "
    "each of scheduledsend.hold / cancel, which the EWS path (PidTagDeferredSendTime, "
    "tests/ews/test_ews_send_later.py) and the relay's release share; the web's own checks are "
    "pinned by tests/web/mail/test_scheduled.py",
    "admin.user_sharing": "delegates and folder permissions set by an admin through "
    "adminops.sharing, which the CLI shares (audited); the mailbox-side effect is covered by "
    "the sharing tests, not by a web parity test",
}

#: Public ``session`` functions that only READ (no store write), per module. Anything not listed
#: here is a write and must have a parity test.
READS: dict[str, set[str]] = {
    "calendar.model": {  # the whole module is the read side of the Calendar
        "calendar_change_number",  # an open rename form's check (live.js): one number
        "calendar_folder",
        "calendars_of",
        "event_change_number",  # an open event editor's check (live.js): one number
        "event_detail",
        "event_item",
        "invitation_count",
        "invitations_of",
        "invitee_suggestions",
        "live_folder_fids",
        "load_page",
        "new_event_input",  # builds the editor's defaults; writes nothing
        "owner_label",
        "rows_between",
        "search_rows",
        "search_window",  # search_rows and the events it left out (calendar audit K1b)
        "window_rows",  # rows_between and the events it left out (calendar audit K1b)
    },
    "calendar.calendars": {"event_count"},  # counts a calendar's events (for the delete dialog)
    "contacts.model": {
        "contact_photo",
        "contacts_folder",
        "contacts_for_export",
        "contacts_page",
        "contacts_prefs",  # reads the web's own preference row
        "existing_contact_mids",  # which of the selected ids exist (the delete dialog's count)
        "get_contact",
        "get_group",
        "list_contacts",
        "list_groups",
    },
    "mail.model": {
        "attachment_content",
        "bodies_of",
        "conversation_details",
        "folder_scope",
        "folder_total",
        "inbox_fid",
        "list_messages",
        "mail_prefs",
        "message_body",
        "message_detail",
        "mime_heads",
        "sidebar",
    },
    "mail.actions": {
        "folder_message_count",
        "in_trash",
        "list_mids",
        "move_destination",
        "target_items",
        "user_folder",
    },
    "mail.drafts": {
        "already_sent",  # the first read of a Send: is its Sent copy there already; reads only
        "attachments_room",
        "draft_state",  # the answer to a request that changes nothing: the draft as it is
        "find_draft",
        "identities",
        "new_compose",  # builds the compose panel's state (a seed); saves nothing
        "primary_domain",
        "read_removal",  # the read phase of remove_file: reads only; the routes run it read-only
        "read_save",  # the read phase of save_draft: reads only; the routes run it read-only
        "read_send",  # the read phase of send_draft: reads only; the routes run it read-only
        "read_upload",  # the read phase of add_file: reads only; the routes run it read-only
        "sent_copy",  # builds the Sent copy's item inside send_draft (covered there)
        "suggest",
    },
    "mail.settings_model": {"load_auto_reply"},
    "notes.model": {
        "note_change_number",
        "note_folder_fids",
        "note_folders",
        "notes_page",
        "get_note",
        "subtree_counts",  # the folders and notes below a folder (the delete dialog's count)
    },
    "reminders.model": {
        "colours_of",
        "reminders_page",
        "subtree_counts",  # the lists and reminders below a list (the delete dialog's count)
        "task_folder_fids",
        "task_folders",
    },
}

#: Functions that write only the web's OWN preference rows (``core.prefs.set_pref`` /
#: ``delete_pref``): no EAS/EWS counterpart exists to compare against. Each has a handler/model
#: test of its own, not a parity test. :func:`test_web_own_state_functions_touch_only_preferences`
#: checks the claim by reading their source.
WEB_OWN_STATE = {
    ("calendar.calendars", "set_colour"),  # Exchange stores no calendar colour: web preference
    ("calendar.calendars", "set_visible"),  # ... nor visibility: web preference
    ("contacts.model", "save_contacts_prefs"),
    ("mail.model", "set_threads"),
    ("mail.model", "allow_remote_for"),
    ("mail.model", "set_mark_read"),
    ("mail.settings_model", "forget_sender"),
    ("mail.settings_model", "save_viewing"),
    ("mail.settings_model", "save_composing"),
}


def _public_session_functions(module_name: str) -> list[str]:
    module = importlib.import_module(f"{APPS}.{module_name}")
    found = []
    for name, function in inspect.getmembers(module, inspect.isfunction):
        if name.startswith("_") or function.__module__ != module.__name__:
            continue
        parameters = list(inspect.signature(function).parameters)
        if parameters and parameters[0] == "session":
            found.append(name)
    return sorted(found)


def _write_functions() -> dict[str, list[str]]:
    return {
        module: [
            name
            for name in _public_session_functions(module)
            if name not in READS.get(module, set())
        ]
        for module in WRITE_MODULES
    }


def _parity_files() -> list[Path]:
    return sorted(TESTS_WEB.rglob("test_*parity*.py"))


def _referenced(path: Path) -> tuple[set[str], set[str]]:
    """``(modules, names)`` of a parity test file: the web modules it imports (as ``apps.X.Y``
    relative to ``web.apps``) and every identifier it uses (names and attributes)."""
    tree = ast.parse(path.read_text("utf-8"))
    prefix = f"{APPS}."
    modules: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith(prefix):
                modules.add(node.module.removeprefix(prefix))
            if node.module.startswith(APPS):
                for alias in node.names:
                    modules.add(f"{node.module.removeprefix(prefix)}.{alias.name}".strip("."))
                    names.add(alias.name)
        elif isinstance(node, ast.Import):
            modules.update(
                alias.name.removeprefix(prefix)
                for alias in node.names
                if alias.name.startswith(prefix)
            )
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Name):
            names.add(node.id)
    return modules, names


def _exercised() -> dict[str, set[str]]:
    """module -> the names some parity test file uses while importing that module."""
    covered: dict[str, set[str]] = {}
    for path in _parity_files():
        modules, names = _referenced(path)
        for module in modules:
            covered.setdefault(module, set()).update(names)
    return covered


def test_there_are_parity_tests_for_every_app() -> None:
    names = {path.name for path in _parity_files()}
    assert {
        "test_parity.py",
        "test_meetings_parity.py",
        "test_actions_parity.py",
        "test_drafts_parity.py",
        "test_settings_parity.py",
        "test_contacts_parity.py",
        "test_reminders_parity.py",
        "test_notes_parity.py",
    } <= names


def test_the_parity_scan_sees_what_the_known_parity_tests_call() -> None:
    """Guards the scan itself: a parser that found nothing would make the next test pass."""
    covered = _exercised()
    assert {"create_note", "save_note", "delete_note"} <= covered["notes.model"]
    assert {"create_contact", "update_contact", "delete_contact"} <= covered["contacts.model"]
    assert {"create_event", "update_event", "delete_event"} <= covered["calendar.writes"]
    assert {"set_flag", "move_messages", "create_mail_folder"} <= covered["mail.actions"]
    assert "save_draft" in covered["mail.drafts"] and "set_completed" in covered["reminders.model"]


def test_every_write_function_of_the_web_apps_is_exercised_by_a_parity_test() -> None:
    covered = _exercised()
    missing = []
    for module, functions in _write_functions().items():
        for name in functions:
            if (module, name) in WEB_OWN_STATE:
                continue
            if name not in covered.get(module, set()):
                missing.append(f"{module}.{name}")
    assert not missing, (
        "no tests/web/**/test_*parity*.py calls these write functions (add a parity test, "
        f"or list the function in READS / WEB_OWN_STATE with the reason): {missing}"
    )


def test_the_write_function_list_is_not_empty_and_the_reads_list_has_no_stale_names() -> None:
    writes = _write_functions()
    assert sum(len(names) for names in writes.values()) > 40
    for module, reads in READS.items():
        existing = set(_public_session_functions(module))
        assert reads <= existing, (
            f"READS names a function {module} no longer has: {reads - existing}"
        )
    for module, name in WEB_OWN_STATE:
        assert name in _public_session_functions(module), f"{module}.{name} no longer exists"


#: The store's mailbox-data writers: a function in WEB_OWN_STATE must not call any of them.
STORE_WRITERS = (
    "create_item",
    "update_item",
    "delete_item",
    "touch_item",
    "move_item",
    "create_folder",
    "update_folder",
    "delete_folder",
    "move_folder",
    "session.add(",
)


def test_web_own_state_functions_touch_only_preferences() -> None:
    for module_name, name in sorted(WEB_OWN_STATE):
        module = importlib.import_module(f"{APPS}.{module_name}")
        source = inspect.getsource(getattr(module, name))
        assert "set_pref(" in source or "delete_pref(" in source, f"{module_name}.{name}"
        used = [writer for writer in STORE_WRITERS if writer in source]
        assert not used, (
            f"{module_name}.{name} writes mailbox data ({used}): it needs a parity test"
        )


def test_no_other_module_under_apps_has_a_session_function_unaccounted_for() -> None:
    accounted = set(WRITE_MODULES) | set(ROUTE_AND_READ_MODULES)
    stray = []
    for info in pkgutil.walk_packages(apps_package.__path__, f"{APPS}."):
        name = info.name.removeprefix(f"{APPS}.")
        if name in accounted or ".dev" in name or name.startswith("dev"):
            continue
        if _public_session_functions(name):
            stray.append(name)
    assert not stray, (
        "these modules have public session functions but are neither a write module nor listed "
        f"in ROUTE_AND_READ_MODULES: {stray}"
    )


@pytest.mark.parametrize(("module", "reason"), sorted(ROUTE_AND_READ_MODULES.items()))
def test_the_modules_that_are_not_write_modules_have_a_stated_reason(
    module: str, reason: str
) -> None:
    assert reason and importlib.import_module(f"{APPS}.{module}")
