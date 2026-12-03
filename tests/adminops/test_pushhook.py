"""The ntfy push of admin notices. Hostile first: nothing from the notice leaves the
machine, a failing helper costs nothing, and the hook is not installed by importing anything."""

from __future__ import annotations

import threading
from typing import Any

from pyexchangeserver.adminops import notices, pushhook
from pyexchangeserver.adminops.helperclient import ComponentResult, HelperUnavailable
from pyexchangeserver.adminops.notices import Notice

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
