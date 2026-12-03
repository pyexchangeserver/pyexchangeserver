"""The Maintenance tab, the job page and the Health checks. Hostile first."""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import func, select

from pyexchangeserver.adminops import jobs
from pyexchangeserver.store import Item, session_scope, user_by_address
from pyexchangeserver.store.models import AdminAudit

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .support import Admin, audit_rows, deliver_mail, finish_job, make_ready_admin, post

VICTIM = "victim@example.invalid"
OTHER = "other@example.invalid"
SUBJECT = "Confidential merger plans"
FUTURE = "2999-01-01 00:00"


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, path, data, token=token)


def _items(admin: Admin, address: str = VICTIM) -> int:
    """The items in one account's mailbox (the admin's own Inbox holds notices)."""
    with session_scope(admin.harness.factory) as s:
        user = user_by_address(s, address)
        assert user is not None and user.mailbox is not None
        return (
            s.scalar(
                select(func.count()).select_from(Item).where(Item.mailbox_id == user.mailbox.id)
            )
            or 0
        )


def _job_id(response) -> str:  # noqa: ANN001
    return response.headers["Location"].rsplit("/", 1)[1]


async def _dry(admin: Admin, user_id: int, kind: str = "empty-mailbox", **extra: str):  # noqa: ANN202
    data = {"before": FUTURE, **extra} if kind == "empty-mailbox" else extra
    return await _post(admin, f"/admin/users/{user_id}/maintenance/{kind}/dry-run", **data)


async def test_a_non_admin_gets_404_on_every_route(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    uid = harness.user.user_id
    token = await harness.csrf_token(alice)
    assert (await alice.get(f"/admin/users/{uid}/maintenance")).status == 404
    assert (await alice.get("/admin/health")).status == 404
    assert (await alice.get("/admin/jobs/" + "0" * 16)).status == 404
    for path in (
        f"/admin/users/{uid}/maintenance/empty-mailbox/dry-run",
        f"/admin/users/{uid}/maintenance/empty-mailbox/apply",
        "/admin/health/check-folders",
        "/admin/health/check-blobs",
        "/admin/jobs/" + "0" * 16 + "/cancel",
    ):
        assert (await post(alice, path, {}, token=token)).status == 404, path


async def test_empty_mailbox_dry_run_first_then_apply_with_the_address_typed(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    deliver_mail(admin.harness, VICTIM, SUBJECT, count=3)
    tab = f"/admin/users/{victim.user_id}/maintenance"
    page = await (await admin.browser.get(tab)).text()
    assert_clean_markup(page)
    assert "Dry run" in page and SUBJECT not in page
    dry = await _dry(admin, victim.user_id)
    text = await finish_job(admin, dry)
    assert "Would remove 3 item(s)" in text and "Nothing was written" in text
    assert SUBJECT not in text and _items(admin) == 3
    assert_clean_markup(text)
    assert "Do it for real" in text
    apply_path = f"{tab}/empty-mailbox/apply"
    # the address must be typed exactly
    for typed in ("", "VICTIM@example.invalid", VICTIM + " "):
        wrong = await _post(admin, apply_path, dry_run=_job_id(dry), confirm_address=typed)
        assert wrong.status == 422 and _items(admin) == 3, typed
    done = await _post(admin, apply_path, dry_run=_job_id(dry), confirm_address=VICTIM)
    result = await finish_job(admin, done)
    assert "Removed 3 item(s)" in result and SUBJECT not in result and _items(admin) == 0
    actions = [r.action for r in audit_rows(admin.harness)]
    assert actions == ["job-start", "job-end", "job-start", "job-end"]


async def test_apply_without_a_matching_dry_run_is_refused_and_changes_nothing(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    other = admin.harness.add_user(OTHER)
    deliver_mail(admin.harness, VICTIM, SUBJECT, count=2)
    apply_path = f"/admin/users/{victim.user_id}/maintenance/empty-mailbox/apply"
    dry_other = await _dry(admin, other.user_id)
    await finish_job(admin, dry_other)
    dry_kind = await _dry(admin, victim.user_id, "reparse-mail")
    await finish_job(admin, dry_kind)
    for dry_id in ("", "x", "0" * 16, "../../etc", _job_id(dry_other), _job_id(dry_kind)):
        response = await _post(admin, apply_path, dry_run=dry_id, confirm_address=VICTIM)
        assert response.status == 422, dry_id
        assert "dry run first" in (await response.text()).lower()
    # an apply is never itself a dry run to apply again
    assert _items(admin) == 2


async def test_apply_needs_the_step_up(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    victim = admin.harness.add_user(VICTIM)
    deliver_mail(admin.harness, VICTIM, SUBJECT, count=2)
    dry = await _dry(admin, victim.user_id)
    await finish_job(admin, dry)
    response = await _post(
        admin,
        f"/admin/users/{victim.user_id}/maintenance/empty-mailbox/apply",
        dry_run=_job_id(dry),
        confirm_address=VICTIM,
    )
    assert response.status == 303 and "/admin/confirm" in response.headers["Location"]
    assert _items(admin) == 2


async def test_odd_input_to_a_dry_run_is_refused_not_run(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    base = f"/admin/users/{victim.user_id}/maintenance"
    for junk in ("", "tomorrow", "2026-13-45", "<script>", "9" * 80):
        bad = await _post(admin, f"{base}/empty-mailbox/dry-run", before=junk)
        assert bad.status == 422, junk
    assert (await _post(admin, f"{base}/format-disk/dry-run")).status == 404
    assert (await _post(admin, "/admin/users/99999/maintenance/reparse-mail/dry-run")).status == 404
    assert (await _post(admin, "/admin/users/abc/maintenance/reparse-mail/dry-run")).status == 404
    assert not audit_rows(admin.harness)


async def test_reparse_and_repair_dry_runs_then_apply(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    deliver_mail(admin.harness, VICTIM, SUBJECT, count=2)
    base = f"/admin/users/{victim.user_id}/maintenance"
    for kind in ("reparse-mail", "repair-all-day"):
        dry = await _dry(admin, victim.user_id, kind)
        text = await finish_job(admin, dry)
        assert "Nothing was written" in text and SUBJECT not in text
        done = await _post(admin, f"{base}/{kind}/apply", dry_run=_job_id(dry))
        applied = await finish_job(admin, done)
        assert "Finished" in applied and SUBJECT not in applied
    assert _items(admin) == 2


async def test_a_second_job_while_one_runs_is_refused_and_a_running_job_can_be_stopped(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    started = threading.Event()

    def blocking(user_id: int, apply: bool) -> jobs.Work:
        def work(ctx: jobs.JobContext) -> jobs.JobResult:
            started.set()
            while True:
                ctx.check()
                threading.Event().wait(0.01)

        return work

    monkeypatch.setattr(jobs, "reparse_work", blocking)
    first = await _dry(admin, victim.user_id, "reparse-mail")
    assert first.status == 303
    assert started.wait(10)
    second = await _dry(admin, victim.user_id, "repair-all-day")
    body = await second.text()
    assert second.status == 422 and "Another job is running" in body
    running = await (await admin.browser.get(first.headers["Location"])).text()
    assert 'data-state="running"' in running and 'hx-trigger="every 2s"' in running
    stop = await _post(admin, first.headers["Location"] + "/cancel")
    assert stop.status == 303
    ended = await finish_job(admin, first)
    assert "Stopped" in ended and "hx-trigger" not in ended
    third = await _dry(admin, victim.user_id, "repair-all-day")  # free again
    await finish_job(admin, third)


async def test_the_job_page_is_for_admins_and_unknown_ids_are_404(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    for junk in ("", "zz", "0" * 15, "0" * 17, "0" * 16, "../x"):
        assert (await admin.browser.get(f"/admin/jobs/{junk}")).status == 404, junk
    assert (await _post(admin, "/admin/jobs/" + "0" * 16 + "/cancel")).status == 404


async def test_health_checks_run_as_read_only_jobs_and_show_counts(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    admin.harness.add_user(VICTIM)
    deliver_mail(admin.harness, VICTIM, SUBJECT)
    page = await (await admin.browser.get("/admin/health")).text()
    assert_clean_markup(page)
    assert "Check the folders" in page and "not built yet" not in page.lower()
    folders = await finish_job(admin, await _post(admin, "/admin/health/check-folders"))
    assert "Every mailbox has its default folders" in folders and "Finished" in folders
    blobs = await finish_job(admin, await _post(admin, "/admin/health/check-blobs", deep="on"))
    assert "blob store" in blobs and SUBJECT not in blobs and "Finished" in blobs
    after = await (await admin.browser.get("/admin/health")).text()
    assert "Check the default folders" in after and SUBJECT not in after
    with session_scope(admin.harness.factory) as s:
        ends = list(s.scalars(select(AdminAudit.action).where(AdminAudit.action == "job-end")))
    assert len(ends) == 2


async def test_deleting_a_user_runs_as_a_job_with_a_refusal_answered_at_once(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    deliver_mail(admin.harness, VICTIM, SUBJECT, count=2)
    await _post(admin, f"/admin/users/{victim.user_id}/disable")
    refused = await _post(admin, f"/admin/users/{victim.user_id}/delete", confirm_address="no")
    assert refused.status == 422 and not [
        r for r in audit_rows(admin.harness) if r.action.startswith("job-")
    ]
    ok = await _post(admin, f"/admin/users/{victim.user_id}/delete", confirm_address=VICTIM)
    text = await finish_job(admin, ok)
    assert "was deleted" in text and "2 item(s)" in text and SUBJECT not in text
