"""The Users panel (list, create, edit names). Hostile first."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from pyexchangeserver import security
from pyexchangeserver.store import Mailbox, User, session_scope
from pyexchangeserver.store.models import AdminAudit, MailDomain, UserAddress

from ..harness import ORIGIN, WebFactory
from ..helpers import assert_clean_markup
from .support import (
    add_domain,
    audit_rows,
    deliver_mail,
    make_admin,
    make_ready_admin,
    post,
    user_row,
)

GOOD = "purple-otter-lamp-92"


async def _create(admin, **fields):  # noqa: ANN001, ANN202
    token = await admin.harness.csrf_token(admin.browser)
    data = {
        "kind": "User",
        "address": "bob@example.invalid",
        "display_name": "Bob",
        "password": GOOD,
        **fields,
    }
    return await post(admin.browser, "/admin/users", data, token=token)


def _count_users(harness) -> int:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        return len(session.scalars(select(User.id)).all())


# ---- who may ----------------------------------------------------------------------------------


async def test_a_signed_in_non_admin_gets_404_for_the_panel_and_cannot_create(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    assert (await alice.get("/admin/users")).status == 404
    assert (await alice.get("/admin/users/new")).status == 404
    token = await harness.csrf_token(alice)
    posted = await post(
        alice, "/admin/users", {"kind": "User", "address": "m@example.invalid"}, token=token
    )
    assert posted.status == 404
    assert user_row(harness, "m@example.invalid") is None


async def test_an_admin_who_has_not_elevated_is_sent_to_elevate(make_web: WebFactory) -> None:
    admin = await make_admin(make_web)
    response = await admin.browser.get("/admin/users", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"].startswith("/admin/elevate")


async def test_create_refuses_a_missing_csrf_token_and_a_foreign_origin(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    data = {"kind": "User", "address": "m@example.invalid", "password": GOOD}
    bare = await admin.browser.post(
        "/admin/users", data=data, headers={"Origin": ORIGIN}, allow_redirects=False
    )
    assert bare.status == 403
    token = await admin.harness.csrf_token(admin.browser)
    foreign = await post(admin.browser, "/admin/users", data, token=token, origin="https://x.test")
    assert foreign.status == 403
    assert user_row(admin.harness, "m@example.invalid") is None


# ---- creating ---------------------------------------------------------------------------------


async def test_a_new_user_is_made_audited_and_the_password_goes_nowhere_else(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    admin = await make_ready_admin(make_web)
    response = await _create(admin, address="Bob@Example.Invalid", given_name="Bob")
    assert response.status == 303
    assert response.headers["Location"].endswith("?notice=created")
    user = user_row(admin.harness, "bob@example.invalid")  # stored lower case
    assert user is not None and user.display_name == "Bob" and not user.is_admin
    assert security.verify_password(user.password_hash, GOOD)
    with session_scope(admin.harness.factory) as session:
        box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert box is not None and box.mailbox_type == "User"
    rows = [r for r in audit_rows(admin.harness) if r.action == "user-create"]
    assert len(rows) == 1
    assert rows[0].target == "bob@example.invalid" and rows[0].actor == admin.user.address
    assert rows[0].actor_id == admin.user.user_id
    with session_scope(admin.harness.factory) as session:
        dump = json.dumps(
            [[r.detail, r.target, r.actor] for r in session.scalars(select(AdminAudit))]
        )
    assert GOOD not in dump and GOOD not in caplog.text


async def test_a_room_and_a_no_login_mailbox_need_no_password_and_are_never_admin(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    room = await _create(admin, kind="Room", address="boardroom@example.invalid", password="")
    nologin = await _create(admin, kind="NoLogin", address="reports@example.invalid", password="")
    assert room.status == 303 and nologin.status == 303
    with session_scope(admin.harness.factory) as session:
        r = session.scalar(select(User).where(User.primary_address == "boardroom@example.invalid"))
        n = session.scalar(select(User).where(User.primary_address == "reports@example.invalid"))
        assert r is not None and r.mailbox is not None and r.mailbox.mailbox_type == "Room"
        assert n is not None and n.mailbox is not None and n.mailbox.mailbox_type == "User"
        assert not r.is_admin and not n.is_admin and r.password_hash and n.password_hash
        assert r.password_hash != n.password_hash


async def test_the_domain_of_a_new_address_must_be_a_mail_domain_row(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    before = _count_users(admin.harness)
    response = await _create(admin, address="bob@not-ours.invalid")
    assert response.status == 422
    text = await response.text()
    assert "not-ours.invalid" in text and "mail domains" in text
    assert _count_users(admin.harness) == before
    assert not [r for r in audit_rows(admin.harness) if r.action == "user-create"]


@pytest.mark.parametrize(
    "address",
    [
        "no-at-sign.example.invalid",
        "a b@example.invalid",
        "bob@@example.invalid",
        "<script>alert(1)</script>@example.invalid",
        "bob@example.invalid\r\nBcc: x@y.test",
        "Bob <bob@example.invalid>",
        '"quoted"@example.invalid',
        "bob@[127.0.0.1]",
        "b\u2028ob@example.invalid",
        "bob@exämple.invalid",
        "x" * 65 + "@example.invalid",
        "",
        "bob@example.invalid\x00",
    ],
)
async def test_an_address_with_odd_characters_is_refused_and_makes_nothing(
    make_web: WebFactory, address: str
) -> None:
    admin = await make_ready_admin(make_web)
    before = _count_users(admin.harness)
    response = await _create(admin, address=address)
    assert response.status == 422
    assert _count_users(admin.harness) == before
    assert not [r for r in audit_rows(admin.harness) if r.action == "user-create"]


async def test_an_internationalised_address_is_accepted(make_web: WebFactory) -> None:
    """RFC 6531: a local part may be UTF-8 (SMTPUTF8), so an account may have one."""
    admin = await make_ready_admin(make_web)
    before = _count_users(admin.harness)
    response = await _create(admin, address="bøb@example.invalid")
    assert response.status < 400
    assert _count_users(admin.harness) == before + 1
    assert user_row(admin.harness, "bøb@example.invalid") is not None


async def test_an_address_already_used_as_a_primary_or_an_alias_is_refused(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    other = admin.harness.add_user("carol@example.invalid", aliases=["c@example.invalid"])
    assert other.user_id
    assert (await _create(admin, address="CAROL@example.invalid")).status == 422
    assert (await _create(admin, address="c@example.invalid")).status == 422
    assert (await _create(admin, address=admin.user.address)).status == 422


async def test_the_password_policy_applies_and_the_refused_password_is_not_echoed(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    for weak in ("short", "password1234", "bob-bob-bob-bob-bob", "aaaaaaaaaaaaaaaa", ""):
        response = await _create(admin, password=weak)
        assert response.status == 422, weak
        text = await response.text()
        assert 'value="' + weak + '"' not in text or weak == ""
    assert user_row(admin.harness, "bob@example.invalid") is None


async def test_the_generator_fills_in_a_password_that_passes_the_policy_and_makes_nothing(
    make_web: WebFactory,
) -> None:
    from pyexchangeserver.adminops import passwords

    admin = await make_ready_admin(make_web)
    before = _count_users(admin.harness)
    response = await _create(admin, password="", generate="1")
    assert response.status == 200
    text = await response.text()
    import re

    match = re.search(r'name="password"[^>]*value="([^"]+)"', text) or re.search(
        r'value="([^"]+)"[^>]*name="password"', text
    )
    assert match is not None
    assert not passwords.problems(match.group(1), "bob@example.invalid")
    assert _count_users(admin.harness) == before
    assert not audit_rows(admin.harness)


async def test_a_display_name_holding_markup_is_stored_and_shown_escaped(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    evil = "<img src=x onerror=alert(1)><script>boom()</script>\"'"
    assert (await _create(admin, display_name=evil)).status == 303
    user = user_row(admin.harness, "bob@example.invalid")
    assert user is not None and user.display_name == evil
    listing = await (await admin.browser.get("/admin/users")).text()
    detail = await (await admin.browser.get(f"/admin/users/{user.id}")).text()
    for page in (listing, detail):
        assert "<script>boom" not in page and "<img src=x" not in page
        assert "&lt;script&gt;boom()" in page
        assert_clean_markup(page)


async def test_names_with_control_characters_or_too_long_are_refused(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    assert (await _create(admin, display_name="Bob\x07Bell")).status == 422
    assert (await _create(admin, display_name="x" * 300)).status == 422
    assert (await _create(admin, given_name="y" * 200)).status == 422
    assert user_row(admin.harness, "bob@example.invalid") is None


# ---- the list ---------------------------------------------------------------------------------


async def test_the_list_searches_filters_and_shows_counts_but_never_mail(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    harness = admin.harness
    harness.add_user("carol@example.invalid", aliases=["sales@example.invalid"])
    harness.add_user("dave@example.invalid", active=False)
    await _create(admin, kind="Room", address="boardroom@example.invalid", password="")
    deliver_mail(harness, "carol@example.invalid", subject="TOPSECRET-SUBJECT", count=3)

    async def page(query: str = "") -> str:
        response = await admin.browser.get(f"/admin/users{query}")
        assert response.status == 200
        return await response.text()

    everyone = await page()
    for address in ("carol@example.invalid", "dave@example.invalid", "boardroom@example.invalid"):
        assert address in everyone
    assert "TOPSECRET" not in everyone and "the body of" not in everyone
    assert "Admin</span>" in everyone  # the badge of the admin
    assert "Disabled" in everyone
    assert "sales@example.invalid" not in everyone  # an alias is searchable, not listed
    found = await page("?q=sales")
    assert "carol@example.invalid" in found and "dave@example.invalid" not in found
    assert "dave@example.invalid" in await page("?state=disabled")
    assert "carol@example.invalid" not in await page("?state=disabled")
    only_rooms = await page("?kind=Room")
    assert "boardroom" in only_rooms and "carol@" not in only_rooms
    assert admin.user.address in await page("?state=admin")
    assert "carol@example.invalid" not in await page("?state=admin")
    # wildcards are ordinary characters
    assert "No account matches" in await page("?q=%25")
    assert "No account matches" in await page("?q=_")
    # junk parameters do not break it
    assert (await admin.browser.get("/admin/users?page=-3&state=zzz&kind=%00")).status == 200
    assert (await admin.browser.get("/admin/users?page=99999999999999")).status == 200
    carol = user_row(harness, "carol@example.invalid")
    assert carol is not None
    detail = await (await admin.browser.get(f"/admin/users/{carol.id}")).text()
    assert "3 item(s)" in detail and "mail" in detail and "TOPSECRET" not in detail


async def test_a_detail_page_of_nothing_is_the_plain_404(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    for path in ("/admin/users/999999", "/admin/users/abc", "/admin/users/-1", "/admin/users/1e3"):
        assert (await admin.browser.get(path)).status == 404, path


# ---- editing names ----------------------------------------------------------------------------


async def test_names_are_edited_audited_and_the_address_stays(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    other = admin.harness.add_user("carol@example.invalid")
    token = await admin.harness.csrf_token(admin.browser)
    response = await post(
        admin.browser,
        f"/admin/users/{other.user_id}/names",
        {"display_name": "Carol <b>C</b>", "given_name": "Carol", "surname": "Chen"},
        token=token,
    )
    assert response.status == 303 and response.headers["Location"].endswith("?notice=names")
    user = user_row(admin.harness, "carol@example.invalid")
    assert user is not None
    assert (user.display_name, user.given_name, user.surname) == ("Carol <b>C</b>", "Carol", "Chen")
    assert [r.action for r in audit_rows(admin.harness)] == ["user-edit-names"]
    # unchanged names write nothing; bad names change nothing
    await post(
        admin.browser,
        f"/admin/users/{other.user_id}/names",
        {"display_name": "Carol <b>C</b>", "given_name": "Carol", "surname": "Chen"},
        token=token,
    )
    bad = await post(
        admin.browser,
        f"/admin/users/{other.user_id}/names",
        {"display_name": "x\x00y", "given_name": "", "surname": ""},
        token=token,
    )
    assert bad.status == 422
    assert [r.action for r in audit_rows(admin.harness)] == ["user-edit-names"]
    gone = await post(admin.browser, "/admin/users/99999/names", {}, token=token)
    assert gone.status == 422 or gone.status == 404
    with session_scope(admin.harness.factory) as session:
        assert session.scalar(select(UserAddress.id)) is None


# ---- the address is chosen in one of the server's domains -------------------------------------


async def test_the_new_account_form_offers_only_the_servers_domains_primary_first(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    add_domain(admin.harness, "aaa.invalid")
    with session_scope(admin.harness.factory) as session:
        session.add(MailDomain(name="zzz.invalid", is_primary=True))
    page = await (await admin.browser.get("/admin/users/new")).text()
    assert_clean_markup(page)
    assert 'name="address_local"' in page and 'name="address_domain"' in page
    assert 'type="email"' not in page  # no free address box
    picked = page[page.index('name="address_domain"') :]
    picked = picked[: picked.index("</select>")]
    assert picked.index("zzz.invalid") < picked.index("aaa.invalid") < picked.index("example.inv")


async def test_an_account_is_made_from_the_name_and_the_chosen_domain(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    response = await _create(
        admin, address="", address_local="Dana", address_domain="example.invalid"
    )
    assert response.status == 303
    assert user_row(admin.harness, "dana@example.invalid") is not None


async def test_a_posted_domain_that_is_not_the_servers_is_still_refused(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    before = _count_users(admin.harness)
    response = await _create(
        admin, address="", address_local="dana", address_domain="not-ours.invalid"
    )
    assert response.status == 422
    assert _count_users(admin.harness) == before


async def test_a_refused_form_comes_back_with_the_name_and_the_domain_kept(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    add_domain(admin.harness, "aaa.invalid")
    response = await _create(
        admin,
        address="",
        address_local="dana",
        address_domain="aaa.invalid",
        password="short",
    )
    assert response.status == 422
    page = await response.text()
    assert 'value="dana"' in page
    assert '<option value="aaa.invalid" selected' in page
