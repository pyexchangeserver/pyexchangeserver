"""The Logs panel. Hostile first: ``<script>`` in a journal line, a unit or level
that is not on the list, the helper absent."""

from __future__ import annotations

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .fake_helper import FakeHelper
from .support import make_ready_admin

HOSTILE = "Nov 06 12:00:00 host pyexchangeserver[1]: <script>alert(1)</script> &amp; \x1b[31mred"


async def test_a_non_admin_gets_404(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    assert (await harness.browser(harness.user).get("/admin/logs")).status == 404


async def test_journal_lines_are_escaped_text(make_web: WebFactory, helper: FakeHelper) -> None:
    helper.absent = False
    helper.journal_lines = (HOSTILE, "a second line")
    admin = await make_ready_admin(make_web)
    page = await (await admin.browser.get("/admin/logs")).text()
    assert "<script>alert" not in page and "&lt;script&gt;" in page and "&amp;amp;" in page
    assert "a second line" in page
    assert_clean_markup(page)
    assert helper.calls[-1] == (
        "journal",
        {"unit": "pyexchangeserver", "level": "info", "lines": 100},
    )


async def test_unit_level_and_count_come_from_fixed_lists(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    admin = await make_ready_admin(make_web)
    ok = await admin.browser.get("/admin/logs?unit=litestream&level=err&lines=50")
    assert ok.status == 200
    assert helper.calls[-1] == ("journal", {"unit": "litestream", "level": "err", "lines": 50})
    for query in (
        "unit=../../etc/passwd",
        "unit=pyexchangeserver%0aid",
        "level=<script>",
        "unit=sshd",
    ):
        calls = len(helper.calls)
        response = await admin.browser.get(f"/admin/logs?{query}")
        assert response.status == 422 and "<script>" not in await response.text(), query
        unit = helper.calls[calls][1]["unit"] if len(helper.calls) > calls else "pyexchangeserver"
        assert unit == "pyexchangeserver"
    # a silly count is clamped, not passed on
    await admin.browser.get("/admin/logs?lines=99999")
    assert helper.calls[-1][1]["lines"] == 500
    await admin.browser.get("/admin/logs?lines=0")
    assert helper.calls[-1][1]["lines"] == 1
    await admin.browser.get("/admin/logs?lines=abc")
    assert helper.calls[-1][1]["lines"] == 100


async def test_without_the_helper_it_says_so_and_shows_the_command(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    page = await (await admin.browser.get("/admin/logs?unit=litestream")).text()
    assert "not running" in page
    assert "journalctl -u litestream -p info -n 100 --no-pager" in page
