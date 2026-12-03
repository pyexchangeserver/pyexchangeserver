"""``pyexchange-admin add-user`` / ``set-password`` can be given a password only as
an argument (``--password VALUE``) or at a prompt, and the argument sits in the process list.

Attacker: another local account (model 5) reading ``/proc/<pid>/cmdline`` (the box mounts ``/proc``
without ``hidepid``, so every account can) while the command runs, or the shell history of whoever
typed it. A script that provisions a password has no other way to give it than ``--password``.

Today only root has a login shell on the box, so the exposure is negligible (Info / Low). The fix
is therefore additive and ``--password`` stays: ``interop/boot_server.py`` (frozen),
``scripts/windows_smoke.py`` and about 25 test call sites use it.

Secure behaviour asserted: ``--password-stdin`` reads the password from standard input on both
commands (one line, the line end removed and nothing else, an empty one refused); ``--password``
works as it did, its output and exit status unchanged, and warns once on stderr (never stdout,
which scripts read) that it is visible to other local processes and in shell history and points at
``--password-stdin``; the two options cannot be combined; and with neither the commands prompt as
before, with no warning.

Controls (they pass without the fix, and what the fix must keep): ``--password`` and the prompt
give the same output, exit status and refusals as before.
"""

from __future__ import annotations

import getpass
import io
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin.cli import main
from pyexchangeserver.eas.auth import AuthCache, AuthError, authenticate
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)

ALICE = "alice@example.com"
BOB = "bob@example.com"
OLD = "the-old-password"
NEW = "a-brand-new-password"
#: What ``set-password`` has always printed, and all it prints on stdout.
SET_OUT = f"password updated for {ALICE}\n"
#: And ``add-user`` for bob.
ADD_OUT = rf"created user {BOB} \(id=\d+\) with default folders\n"

#: Exit status, stdout, stderr: what a shell sees of one run.
Result = tuple[int, str, str]


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sessionmaker[Session]:
    """A database with alice (password ``OLD``), named by the environment the commands read."""
    url = f"sqlite+pysqlite:///{tmp_path / 'auth4.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, OLD)
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    return factory


def _admin(capsys: pytest.CaptureFixture[str], *argv: str) -> Result:
    """Run the admin command line in this process and report what a shell would see of it."""
    try:
        status = main(list(argv))
    except SystemExit as exit_:  # argparse's usage errors, and the refusals that carry a message
        code = exit_.code
        if isinstance(code, str):
            print(code, file=sys.stderr)  # what Python does with a message before it exits 1
        status = code if isinstance(code, int) else (0 if code is None else 1)
    out, err = capsys.readouterr()
    return status, out, err


def _stdin(monkeypatch: pytest.MonkeyPatch, text: str) -> io.StringIO:
    stream = io.StringIO(text)
    monkeypatch.setattr(sys, "stdin", stream)
    return stream


def _prompts(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Answer the hidden prompts in order; returns the prompts as they are asked."""
    asked: list[str] = []
    replies = iter(answers)

    def fake_getpass(prompt: str = "Password: ", stream: object = None) -> str:
        asked.append(prompt)
        return next(replies)

    monkeypatch.setattr(getpass, "getpass", fake_getpass)
    return asked


def _signs_in(store: sessionmaker[Session], address: str, password: str) -> bool:
    """The sign-in of EAS, EWS, Autodiscover and SMTP (a fresh cache, so nothing is remembered)."""
    with session_scope(store) as session:
        try:
            authenticate(session, (address, password), AuthCache())
        except AuthError:
            return False
    return True


def _user_exists(store: sessionmaker[Session], address: str) -> bool:
    with session_scope(store) as session:
        return user_by_address(session, address) is not None


def _assert_the_warning(err: str, password: str) -> None:
    """``err`` is exactly one line that says what the spec says and does not repeat the password."""
    assert len(err.splitlines()) == 1, f"one warning line on stderr expected, got {err!r}"
    line = err.lower()
    assert "visible to other local processes" in line
    assert "shell history" in line
    assert "--password-stdin" in line
    assert password not in err


# -- the new option --------------------------------------------------------------------------------


def test_set_password_takes_the_password_from_standard_input(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stdin(monkeypatch, NEW + "\n")
    assert _admin(capsys, "set-password", ALICE, "--password-stdin") == (0, SET_OUT, "")
    assert _signs_in(store, ALICE, NEW)
    assert not _signs_in(store, ALICE, NEW + "\n"), "the newline must not be part of the password"
    assert not _signs_in(store, ALICE, OLD)


def test_add_user_takes_the_password_from_standard_input(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stdin(monkeypatch, NEW + "\n")
    status, out, err = _admin(capsys, "add-user", BOB, "--password-stdin", "--display-name", "Bob")
    assert status == 0 and err == ""
    assert re.fullmatch(ADD_OUT, out), out
    assert _signs_in(store, BOB, NEW)
    assert not _signs_in(store, BOB, NEW + "\n")


@pytest.mark.parametrize(
    ("typed", "password"),
    [
        pytest.param("secret\n", "secret", id="lf"),
        pytest.param("secret\r\n", "secret", id="crlf"),
        pytest.param("secret", "secret", id="no-line-end"),
        pytest.param("  spaced out \n", "  spaced out ", id="spaces-are-kept"),
        pytest.param("first\nsecond\n", "first", id="only-the-first-line"),
    ],
)
def test_only_the_line_end_is_taken_off_the_line(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    typed: str,
    password: str,
) -> None:
    _stdin(monkeypatch, typed)
    assert _admin(capsys, "set-password", ALICE, "--password-stdin")[0] == 0
    assert _signs_in(store, ALICE, password)
    assert not _signs_in(store, ALICE, OLD)


@pytest.mark.parametrize("typed", ["", "\n", "\r\n"], ids=["no-input", "blank-line", "blank-crlf"])
def test_set_password_refuses_an_empty_password(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    typed: str,
) -> None:
    _stdin(monkeypatch, typed)
    status, out, err = _admin(capsys, "set-password", ALICE, "--password-stdin")
    assert status == 1 and out == ""
    assert "empty" in err
    assert _signs_in(store, ALICE, OLD), "a refused password must leave the old one in place"


@pytest.mark.parametrize("typed", ["", "\n", "\r\n"], ids=["no-input", "blank-line", "blank-crlf"])
def test_add_user_refuses_an_empty_password(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    typed: str,
) -> None:
    _stdin(monkeypatch, typed)
    status, out, err = _admin(capsys, "add-user", BOB, "--password-stdin")
    assert status == 1 and out == ""
    assert "empty" in err
    assert not _user_exists(store, BOB), "a refused password must not create the user"


# -- --password: still works, now with a warning on stderr -----------------------------------------


def test_set_password_option_still_works_and_warns_on_stderr(
    store: sessionmaker[Session], capsys: pytest.CaptureFixture[str]
) -> None:
    status, out, err = _admin(capsys, "set-password", ALICE, "--password", NEW)
    assert (status, out) == (0, SET_OUT), "stdout and the exit status are what they were"
    _assert_the_warning(err, NEW)
    assert _signs_in(store, ALICE, NEW)
    assert not _signs_in(store, ALICE, OLD)


def test_add_user_option_still_works_and_warns_on_stderr(
    store: sessionmaker[Session], capsys: pytest.CaptureFixture[str]
) -> None:
    status, out, err = _admin(capsys, "add-user", BOB, "--password", NEW, "--display-name", "Bob")
    assert status == 0 and re.fullmatch(ADD_OUT, out), "stdout and the exit status are as before"
    _assert_the_warning(err, NEW)
    assert _signs_in(store, BOB, NEW)


def test_the_password_option_still_refuses_an_unknown_user_as_before(
    store: sessionmaker[Session], capsys: pytest.CaptureFixture[str]
) -> None:
    status, out, err = _admin(capsys, "set-password", "ghost@example.com", "--password", NEW)
    assert (status, out) == (1, "")
    assert "no such user: ghost@example.com" in err, "the refusal is still said, with the warning"
    assert _signs_in(store, ALICE, OLD)


# -- the two options are one choice ----------------------------------------------------------------


@pytest.mark.parametrize(
    "order",
    [
        ("--password", "typed-as-argument", "--password-stdin"),
        ("--password-stdin", "--password", "x"),
    ],
    ids=["password-first", "stdin-first"],
)
@pytest.mark.parametrize("command", [("set-password", ALICE), ("add-user", BOB)])
def test_the_two_options_cannot_be_combined(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, str],
    order: tuple[str, ...],
) -> None:
    stdin = _stdin(monkeypatch, "typed-on-stdin\n")
    status, out, err = _admin(capsys, *command, *order)
    assert status != 0 and out == ""
    assert "unrecognized" not in err, "the option must exist; it is the pair that is refused"
    assert "not allowed with" in err or "cannot be combined" in err
    assert stdin.read() == "typed-on-stdin\n", "a refused command must not read standard input"
    assert _signs_in(store, ALICE, OLD)
    assert not _user_exists(store, BOB)


def test_no_login_cannot_be_combined_with_a_password_from_standard_input(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stdin = _stdin(monkeypatch, NEW + "\n")
    status, out, err = _admin(capsys, "add-user", BOB, "--no-login", "--password-stdin")
    assert (status, out) == (1, "")
    assert "--no-login" in err and "--password-stdin" in err and "cannot be combined" in err
    assert stdin.read() == NEW + "\n"
    assert not _user_exists(store, BOB)


def test_no_login_is_still_refused_with_the_password_option(
    store: sessionmaker[Session], capsys: pytest.CaptureFixture[str]
) -> None:
    status, out, err = _admin(capsys, "add-user", BOB, "--no-login", "--password", NEW)
    assert (status, out) == (1, "")
    assert err == "--no-login and --password cannot be combined\n"  # as before, no warning added
    assert not _user_exists(store, BOB)


# -- neither option: the prompt, as before ---------------------------------------------------------


@pytest.mark.parametrize(
    "options", [(), ("--password", "")], ids=["no-option", "empty-password-option"]
)
def test_without_a_password_set_password_still_prompts_twice(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: tuple[str, ...],
) -> None:
    asked = _prompts(monkeypatch, NEW, NEW)
    stdin = _stdin(monkeypatch, "not-the-password\n")
    assert _admin(capsys, "set-password", ALICE, *options) == (0, SET_OUT, "")  # no warning either
    assert asked == ["Password: ", "Confirm password: "]
    assert stdin.read() == "not-the-password\n", "the prompt must not read standard input"
    assert _signs_in(store, ALICE, NEW)


def test_without_a_password_add_user_still_prompts_twice(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asked = _prompts(monkeypatch, NEW, NEW)
    status, out, err = _admin(capsys, "add-user", BOB)
    assert status == 0 and err == "" and re.fullmatch(ADD_OUT, out), (out, err)
    assert asked == ["Password: ", "Confirm password: "]
    assert _signs_in(store, BOB, NEW)


def test_prompted_passwords_that_differ_are_still_refused(
    store: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prompts(monkeypatch, NEW, NEW + "x")
    status, out, err = _admin(capsys, "set-password", ALICE)
    assert (status, out) == (1, "")
    assert "passwords do not match" in err
    assert _signs_in(store, ALICE, OLD)


# -- as a program: the real streams and exit status ------------------------------------------------


def _shell(*argv: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    """The admin command line as its own process (the database is named by the environment)."""
    return subprocess.run(
        [sys.executable, "-m", "pyexchangeserver.admin.cli", *argv],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_a_process_takes_the_password_from_a_pipe(store: sessionmaker[Session]) -> None:
    done = _shell("set-password", ALICE, "--password-stdin", stdin=NEW + "\n")
    assert (done.returncode, done.stdout, done.stderr) == (0, SET_OUT, "")
    assert _signs_in(store, ALICE, NEW)


def test_a_process_refuses_an_empty_pipe(store: sessionmaker[Session]) -> None:
    done = _shell("set-password", ALICE, "--password-stdin")
    assert done.returncode == 1 and done.stdout == ""
    assert "empty" in done.stderr
    assert _signs_in(store, ALICE, OLD)


def test_a_process_keeps_the_warning_off_stdout(store: sessionmaker[Session]) -> None:
    done = _shell("set-password", ALICE, "--password", NEW)
    assert (done.returncode, done.stdout) == (0, SET_OUT), "what a script reads is as it was"
    _assert_the_warning(done.stderr, NEW)
    assert _signs_in(store, ALICE, NEW)


# -- the help says so ------------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["add-user", "set-password"])
def test_the_help_of_both_commands_names_the_option(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    status, out, err = _admin(capsys, command, "--help")
    assert (status, err) == (0, "")
    assert "--password-stdin" in out
