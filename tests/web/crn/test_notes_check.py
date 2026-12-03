"""The note editor's check (F7): ``GET /notes/n/{mid}/check?cn=`` answers ``204`` while the note is
the version the open editor holds, else ``200`` with ``changed`` (it moved on) or ``gone`` (deleted,
or not in this mailbox: byte for byte the answer for an id nobody has). Never a 4xx: the browser
logs a console error for each. ``live.js`` asks it before it shows "changed somewhere else" over an
editor with unsaved text; ``notes.js`` asks it to hide the bar of the user's own save."""

from __future__ import annotations

from pyexchangeserver.store import current_watermark, session_scope
from pyexchangeserver.web.apps.notes import model as m
from pyexchangeserver.web.dev.notes import WEEKEND

from ..harness import WebFactory, WebHarness
from ..helpers import assert_cross_mailbox_gone, parse
from .web_helpers import box_of, browser_of

UNCHANGED = (204, "")
CHANGED = (200, "changed")
GONE = (200, "gone")


async def _check(browser, path: str) -> tuple[int, str]:  # noqa: ANN001
    """The check's status and body."""
    response = await browser.get(path)
    return response.status, await response.text()


def _note(harness: WebHarness, subject: str = "Plan") -> int:
    return box_of(harness).write(m.add_note, 0, subject=subject, body=WEEKEND, native=2).mid


def _cn(harness: WebHarness, mid: int) -> str:
    note = box_of(harness).read(m.get_note, mid)
    assert note is not None
    return str(note.change_number)


async def test_the_editor_names_its_check_and_the_check_follows_the_saved_version(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    mid = _note(harness)
    browser = await browser_of(harness)
    page = parse(await (await browser.get(f"/notes/n/{mid}")).text())
    (form,) = page.xpath('//form[@id="note-form"]')
    assert form.get("data-check-url") == f"/notes/n/{mid}/check"
    cn = page.xpath('//input[@id="note-cn"]')[0].get("value")
    assert await _check(browser, f"/notes/n/{mid}/check?cn={cn}") == UNCHANGED
    saved = await browser.post(f"/notes/n/{mid}", {"cn": cn, "html": "<div>edited</div>"})
    assert saved.status == 200
    new = str((await saved.json())["cn"])
    assert new != cn
    assert await _check(browser, f"/notes/n/{mid}/check?cn={cn}") == CHANGED  # the old form
    assert await _check(browser, f"/notes/n/{mid}/check?cn={new}") == UNCHANGED  # the saved one


async def test_other_changes_of_the_mailbox_do_not_touch_the_check(make_web: WebFactory) -> None:
    harness = await make_web()
    mid = _note(harness)
    browser = await browser_of(harness)
    cn = _cn(harness, mid)
    assert await _check(browser, f"/notes/n/{mid}/check?cn={cn}") == UNCHANGED
    _note(harness, "Another note")  # another note, and a new folder
    box_of(harness).write(m.create_notes_folder, "Recipes")
    assert await _check(browser, f"/notes/n/{mid}/check?cn={cn}") == UNCHANGED


async def test_a_deleted_note_is_gone_and_an_unusable_number_is_changed(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    mid = _note(harness)
    browser = await browser_of(harness)
    cn = _cn(harness, mid)
    for query in ("", "?cn=", "?cn=abc", "?cn=-1", "?cn=" + "9" * 40):
        assert await _check(browser, f"/notes/n/{mid}/check{query}") == CHANGED, query
    gone = await browser.post(f"/notes/n/{mid}/delete")
    assert gone.status == 303
    assert await _check(browser, f"/notes/n/{mid}/check?cn={cn}") == GONE
    for bad in ("abc", "-1", "1" + "0" * 30):  # the route refuses it (live.js: "unknown", no bar)
        assert (await browser.get(f"/notes/n/{bad}/check?cn=1")).status == 404


async def test_the_check_answers_one_word_or_nothing_and_changes_nothing(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    mid = _note(harness)
    browser = await browser_of(harness)
    cn_now = _cn(harness, mid)
    with session_scope(harness.factory) as session:
        before = current_watermark(session, box_of(harness).mailbox_id)
    for cn, status, body in ((cn_now, 204, ""), ("0", 200, "changed")):
        response = await browser.get(f"/notes/n/{mid}/check?cn={cn}")
        assert (response.status, await response.text()) == (status, body)
        assert response.headers["Cache-Control"] == "no-store"
        if body:
            assert response.headers["Content-Type"].startswith("text/plain")
    with session_scope(harness.factory) as session:
        assert current_watermark(session, box_of(harness).mailbox_id) == before


async def test_another_mailboxs_note_answers_like_an_id_nobody_has(make_web: WebFactory) -> None:
    harness = await make_web()
    mid = _note(harness, "Private")
    cn = _cn(harness, mid)
    other = harness.add_user("mallory@example.invalid")
    intruder = harness.browser(other)
    # the owner's id with the owner's right number, so that only the mailbox can make the difference
    await assert_cross_mailbox_gone(
        intruder, f"/notes/n/{mid}/check?cn={cn}", f"/notes/n/{10**9}/check?cn={cn}"
    )


async def test_a_visitor_without_a_session_gets_no_answer(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    response = await harness.client.get("/notes/n/1/check?cn=1", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"].startswith("/signin")
