"""The ntfy push of admin notices. Hostile first: nothing from the notice leaves the
machine, a failing helper costs nothing, and the hook is not installed by importing anything.
Then the two ways out (the root helper, or a container's own POST), what the log says when one
fails, and when a push is made at all: once what it tells of has been committed."""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from alert_service import TOPIC, AlertService, alert_service
from pyexchangeserver import __main__ as server_main
from pyexchangeserver.adminops import anchor, deployment, notices, pushhook
from pyexchangeserver.adminops.helperclient import (
    ComponentResult,
    HelperClient,
    HelperRefused,
    HelperTimeout,
    HelperUnavailable,
)
from pyexchangeserver.adminops.notices import Notice
from pyexchangeserver.config import Config
from pyexchangeserver.store import create_user, session_scope

LEAK = "eve@example.invalid 203.0.113.9 <script>alert(1)</script> Mozilla/5.0"


class FakeClient:
    sent: list[dict[str, Any]] = []
    fail: Exception | None = None
    thread: str = ""

    async def alerts_send(self, *, title: str, message: str, priority: str = "default"):  # noqa: ANN201
        FakeClient.thread = threading.current_thread().name
        if FakeClient.fail is not None:
            raise FakeClient.fail
        FakeClient.sent.append({"title": title, "message": message, "priority": priority})
        return ComponentResult("sent")


def reset() -> None:
    FakeClient.sent = []
    FakeClient.fail = None


def inline(work) -> None:  # noqa: ANN001
    work()


def test_nothing_of_the_notice_but_its_kind_is_pushed() -> None:
    reset()
    hook = pushhook.make_hook(FakeClient, run=inline)
    for kind in ("elevation-new-address", "admin-granted", "admin-revoked", "password-reset", "x"):
        hook(Notice(kind=kind, subject=f"Subject {LEAK}", body=f"Body {LEAK}"))
    assert len(FakeClient.sent) == 5
    for sent in FakeClient.sent:
        assert "example.invalid" not in repr(sent) and "<script>" not in repr(sent)
        assert "203.0.113.9" not in repr(sent) and "Mozilla" not in repr(sent)
    assert FakeClient.sent[0]["priority"] == "high" and FakeClient.sent[-1]["priority"] == "default"


def test_a_failing_helper_is_swallowed() -> None:
    reset()
    FakeClient.fail = HelperUnavailable("no socket")
    hook = pushhook.make_hook(FakeClient, run=inline)
    hook(Notice(kind="admin-granted", subject="s", body="b"))  # does not raise
    FakeClient.fail = RuntimeError("boom")
    hook(Notice(kind="admin-granted", subject="s", body="b"))
    assert FakeClient.sent == []


def test_by_default_the_push_runs_in_its_own_thread() -> None:
    reset()
    done = threading.Event()

    class Signalling(FakeClient):
        async def alerts_send(self, **kwargs: Any):  # noqa: ANN201
            result = await super().alerts_send(**kwargs)
            done.set()
            return result

    pushhook.make_hook(Signalling)(Notice(kind="admin-revoked", subject="s", body="b"))
    assert done.wait(5)
    assert FakeClient.thread == "ntfy-push"


def test_the_hook_is_not_installed_by_importing_the_modules() -> None:
    assert notices.NTFY_HOOK is None


def test_a_sending_rule_change_says_what_happened_and_names_nobody() -> None:
    reset()
    hook = pushhook.make_hook(FakeClient, run=inline)
    hook(
        Notice(
            kind="sending-rule",
            subject=f"s {LEAK}",
            body=f"b {LEAK}",
            user="alice@example.com",
            detail="awaiting confirmation",
        )
    )
    (sent,) = FakeClient.sent
    assert sent["message"] == pushhook.SENDING_RULE["awaiting confirmation"]
    assert "alice" not in repr(sent) and "@" not in sent["message"]
    assert "example.invalid" not in repr(sent) and "Mozilla" not in repr(sent)
    assert sent["message"] != pushhook.FALLBACK[0]


@pytest.mark.parametrize("kind", ["password-reset", "access-granted", "sending-cap"])
def test_a_notice_to_the_user_alone_is_not_announced_as_one_in_the_admin_inbox(kind: str) -> None:
    sentence, _priority = pushhook.sentence_for(Notice(kind=kind, subject="s", body="b"))
    assert sentence != pushhook.FALLBACK[0] and "Inbox" not in sentence


# -- a container posts the sentence itself ------------------------------------------------------


@pytest.fixture
def service() -> Iterator[AlertService]:
    with alert_service() as running:
        yield running


def in_a_container(address: str | None) -> Config:
    return Config(deployment="docker", ntfy_url=address)


def told(config: Config, notice: Notice) -> None:
    hook = pushhook.hook_for(config, run=inline)
    assert hook is not None
    hook(notice)


GRANTED = Notice(kind="admin-granted", subject=f"Subject {LEAK}", body=f"Body {LEAK}")


def test_a_container_posts_the_sentence_to_the_address_it_was_given(service: AlertService) -> None:
    # (ntfy takes an access token as a part of the address, and the monitor knows no other way)
    told(in_a_container(service.url + "?auth=QmVhcmVyIHRr"), GRANTED)
    (post,) = service.posts
    assert (post.method, post.path) == ("POST", f"/{TOPIC}?auth=QmVhcmVyIHRr")
    assert post.text == "An admin role was granted."
    assert post.headers["Title"] == "pyexchangeserver admin" and post.headers["Priority"] == "high"
    assert "example.invalid" not in repr(post) and "Mozilla" not in repr(post)


def test_the_address_comes_from_the_monitors_line_and_stays_out_of_sight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DEPLOYMENT", "docker")
    assert Config.from_env().ntfy_url is None
    monkeypatch.setenv("PYX_NTFY_URL", f" https://ntfy.example.org/{TOPIC} ")
    config = Config.from_env()
    assert config.ntfy_url == f"https://ntfy.example.org/{TOPIC}"
    assert TOPIC not in repr(config)


def test_a_container_without_an_address_pushes_nothing_and_says_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    assert pushhook.hook_for(in_a_container(None)) is None
    pushhook.install(in_a_container(None))
    assert notices.NTFY_HOOK is None and caplog.records == []


def test_outside_a_container_the_helper_is_the_way_whatever_the_environment_says(
    service: AlertService, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset()
    monkeypatch.setattr(pushhook, "HelperClient", FakeClient)
    told(Config(ntfy_url=service.url), GRANTED)
    assert [sent["message"] for sent in FakeClient.sent] == ["An admin role was granted."]
    assert service.posts == []


# -- a push that fails --------------------------------------------------------------------------


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def the_only_warning(caplog: pytest.LogCaptureFixture) -> str:
    """The one WARNING there is, after a look at everything that was logged for the address."""
    for record in caplog.records:
        everything = f"{record.getMessage()} {record.exc_text} {record.exc_info}"
        assert TOPIC not in everything and "127.0.0.1" not in everything, everything
    (warning,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warning.levelno == logging.WARNING
    return warning.getMessage()


def test_a_refused_connection_is_one_warning_without_the_address(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    told(in_a_container(f"http://127.0.0.1:{closed_port()}/{TOPIC}"), GRANTED)
    assert the_only_warning(caplog) == (
        "an alert was not sent to the phone: ConnectionRefusedError"
    )


def test_a_name_that_is_not_found_is_said_without_the_name(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_such_name(*_args: object, **_kwargs: object) -> None:
        raise socket.gaierror(-2, "Name or service not known")

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(socket, "getaddrinfo", no_such_name)
    told(in_a_container(f"https://ntfy.example.org/{TOPIC}"), GRANTED)
    said = the_only_warning(caplog)
    assert said.endswith("the name of the alert server was not found")
    assert "example.org" not in said


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_a_refusal_is_one_warning_with_the_number(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with alert_service(status=status) as service:
        told(in_a_container(service.url), GRANTED)
    assert the_only_warning(caplog).endswith(f"the alert server answered {status}")
    assert len(service.posts) == 1


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_a_failure_and_is_not_followed(
    status: int, service: AlertService, caplog: pytest.LogCaptureFixture
) -> None:
    """The standard library follows most of them with a GET that has no text: a 200, no alert."""
    caplog.set_level(logging.DEBUG)
    with alert_service(status=status, location=service.url) as moved:
        told(in_a_container(moved.url), GRANTED)
    assert the_only_warning(caplog).endswith(f"the alert server answered {status}")
    assert len(moved.posts) == 1 and service.posts == []


def test_an_answer_that_does_not_come_is_given_up(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(pushhook, "POST_LIMIT", 0.2)
    with alert_service(hold=True) as service:
        told(in_a_container(service.url), GRANTED)
    assert the_only_warning(caplog).endswith("the alert server did not answer in time")


@pytest.mark.parametrize(
    "address",
    [
        f"ntfy.example.org/{TOPIC}",
        f"ftp://ntfy.example.org/{TOPIC}",
        f"file:///{TOPIC}",
        f"https:///{TOPIC}",
        f"https://ntfy.example.org:port/{TOPIC}",
        f"https://alex:secret@ntfy.example.org/{TOPIC}",
        f"https://ntfy.example.org/{TOPIC} # my phone",
        f"https://ntfy.example.org/{TOPIC}-\N{LATIN SMALL LETTER E WITH ACUTE}",
    ],
)
def test_an_address_nothing_can_go_to_is_said_at_the_start_and_at_a_push(
    address: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    told(in_a_container(address), GRANTED)
    assert the_only_warning(caplog).endswith("PYX_NTFY_URL is not a web address")
    caplog.clear()
    pushhook.install(in_a_container(address))
    assert the_only_warning(caplog) == (
        "alerts to the phone OFF: PYX_NTFY_URL is not a web address (like https://ntfy.sh/a-topic)"
    )


def test_the_log_of_a_container_says_that_alerts_are_on(
    service: AlertService, caplog: pytest.LogCaptureFixture
) -> None:
    """Whoever has just entered the address can look whether the server has it."""
    caplog.set_level(logging.INFO)
    pushhook.install(in_a_container(service.url))
    assert notices.NTFY_HOOK is not None
    assert [r.getMessage() for r in caplog.records] == [
        "alerts to the phone on: this server sends its own to PYX_NTFY_URL"
    ]
    assert service.posts == []  # (looking at the address sends nothing)


@pytest.mark.parametrize(
    ("guide", "quoted"),
    [
        ("install-docker.md", "alerts to the phone on"),
        ("operations.md", "an alert was not sent to the phone"),
        ("operations.md", pushhook.TITLE),
    ],
)
def test_the_guides_quote_what_the_log_and_the_phone_say(guide: str, quoted: str) -> None:
    docs = Path(__file__).parents[2] / "docs"
    assert f"`{quoted}`" in (docs / guide).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("failure", "said"),
    [
        (HelperRefused("failed", "no"), 'the helper answered "failed"'),
        (HelperUnavailable("cannot reach the helper"), "the helper did not answer"),
        (HelperTimeout("no answer in 40 s"), "the helper did not answer"),
        # nobody set alerts up: nothing failed
        (HelperRefused("not_configured", "no ntfy URL is configured"), None),
    ],
)
def test_the_helpers_failures_are_warnings_but_not_that_alerts_were_never_set_up(
    failure: Exception, said: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    reset()
    FakeClient.fail = failure
    pushhook.make_hook(FakeClient, run=inline)(GRANTED)
    if said is None:
        assert caplog.records == []
    else:
        assert the_only_warning(caplog).endswith(said)


def test_a_machine_without_the_helper_is_silent_and_a_stopped_helper_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The socket is gone in both cases: its unit removes it when it stops."""
    caplog.set_level(logging.INFO)
    unit = tmp_path / "pyx-admin-helper.socket"
    monkeypatch.setattr(pushhook, "HELPER_UNIT", unit)
    hook = pushhook.make_hook(lambda: HelperClient(str(tmp_path / "no.sock")), run=inline)
    hook(GRANTED)
    assert caplog.records == []
    unit.write_text("[Socket]\n", encoding="utf-8")
    hook(GRANTED)
    assert the_only_warning(caplog).endswith("the helper is stopped")


# -- when it is pushed --------------------------------------------------------------------------


@pytest.fixture
def pushed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The kinds the hook is called with, in order."""
    kinds: list[str] = []
    monkeypatch.setattr(notices, "NTFY_HOOK", lambda notice: kinds.append(notice.kind))
    return kinds


def notice(kind: str) -> Notice:
    return Notice(kind=kind, subject="s", body="b")


@pytest.fixture
def box(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    """A server with one admin: a notice has an Inbox to go to, through a savepoint of its own."""
    with session_scope(factory) as session:
        create_user(session, "alex@x.test", "a password for tests").is_admin = True
    return factory


def test_the_phone_is_told_after_the_commit(box: sessionmaker[Session], pushed: list[str]) -> None:
    with session_scope(box) as session:
        notices.notify_admins(session, notice("one"))
        notices.notify_admins(session, notice("two"))
        assert pushed == []  # two savepoints were released, and nothing is committed yet
    assert pushed == ["one", "two"]
    with session_scope(box) as session:
        create_user(session, "pat@x.test", "a password for tests")
    assert pushed == ["one", "two"]


def test_a_change_that_is_rolled_back_is_told_to_nobody(
    box: sessionmaker[Session], pushed: list[str]
) -> None:
    with pytest.raises(RuntimeError), session_scope(box) as session:
        notices.notify_admins(session, notice("undone"))
        raise RuntimeError("the database is locked")
    with box() as session:
        notices.notify_admins(session, notice("closed without a commit"))
        session.close()
        notices.notify_admins(session, notice("rolled back"))
        session.rollback()
        notices.notify_admins(session, notice("stands"))
        session.commit()
        session.commit()
    assert pushed == ["stands"]


def test_a_savepoint_that_is_rolled_back_takes_its_notices_with_it(
    box: sessionmaker[Session], pushed: list[str]
) -> None:
    """The rules of an arriving mail run in one: if they fail, what they said is undone."""
    with session_scope(box) as session:
        notices.notify_admins(session, notice("before"))
        rules = session.begin_nested()
        notices.notify_admins(session, notice("in the savepoint"))
        with session.begin_nested():
            notices.notify_admins(session, notice("in one released inside it"))
        rules.rollback()
        notices.notify_admins(session, notice("after"))
        with session.begin_nested():
            notices.notify_admins(session, notice("in one that is released"))
    assert pushed == ["before", "after", "in one that is released"]


def test_the_server_sets_the_hook_with_the_web_off_too(
    service: AlertService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mail program can add a rule that forwards on a server that has no web UI."""

    class Enough(Exception):  # noqa: N818
        pass

    def stop(*_args: object) -> None:
        raise Enough

    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / 'm.db'}")
    monkeypatch.setenv("PYEXCHANGE_DEPLOYMENT", "docker")
    monkeypatch.setenv("PYX_NTFY_URL", service.url)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    monkeypatch.setattr(anchor, "install", lambda: None)
    monkeypatch.setattr(deployment, "_MODE", deployment._MODE)  # (put back when the test is over)
    monkeypatch.setattr(server_main, "audit_folder_sets", stop)  # (the store is open by then)
    with pytest.raises(Enough):
        server_main.main([])
    hook = notices.NTFY_HOOK
    assert hook is not None
    hook(notice("admin-revoked"))
    assert service.wait_for(1) == ["An admin role was taken away."]


# -- the command line ---------------------------------------------------------------------------


def test_a_command_waits_for_its_push_and_puts_the_hook_back(service: AlertService) -> None:
    def another(_notice: Notice) -> None: ...

    notices.NTFY_HOOK = another
    with pushhook.during_a_command(in_a_container(service.url)):
        assert notices.NTFY_HOOK is not None and notices.NTFY_HOOK is not another
        notices.NTFY_HOOK(GRANTED)
    assert service.texts == ["An admin role was granted."]  # there, not on its way
    assert notices.NTFY_HOOK is another


def test_a_command_waits_no_longer_than_its_limit_and_says_so_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(pushhook, "COMMAND_LIMIT", 0.3)
    with alert_service(hold=True) as service:
        begun = time.monotonic()
        with pushhook.during_a_command(in_a_container(service.url)):
            assert notices.NTFY_HOOK is not None
            for _ in range(3):
                notices.NTFY_HOOK(GRANTED)
        assert 0.3 <= time.monotonic() - begun < 5
        assert the_only_warning(caplog) == (
            "an alert may not have reached the phone: no answer in time"
        )
        service.release.set()
        for thread in [t for t in threading.enumerate() if t.name == "ntfy-push"]:
            thread.join(10)  # (what it logs is not to turn up in the next test)


def test_a_post_that_got_no_answer_speaks_before_the_command_gives_up() -> None:
    """So the reason is in the log, and one failure is one line."""
    assert pushhook.POST_LIMIT < pushhook.COMMAND_LIMIT <= 10
