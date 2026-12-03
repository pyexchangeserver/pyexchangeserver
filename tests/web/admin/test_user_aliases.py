"""Aliases on the user page. Hostile first."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from pyexchangeserver.adminops import aliases
from pyexchangeserver.store import UserAddress, session_scope

from ..harness import WebFactory
from .support import add_domain, audit_rows, make_ready_admin, post

ZONES = {
    ("example.invalid", "MX"): ["10 mail.example.invalid."],
    ("elsewhere.invalid", "MX"): ["10 mx.other.invalid."],
    ("mail.example.invalid", "A"): ["192.0.2.1"],
    ("mx.other.invalid", "A"): ["198.51.100.9"],
}


@pytest.fixture(autouse=True)
def no_real_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aliases, "dns_lookup", lambda name, rdtype: ZONES.get((name, rdtype), []))


def _aliases(harness) -> list[str]:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        return sorted(session.scalars(select(UserAddress.address)))


async def _add(admin, user_id: int, alias: str):  # noqa: ANN001, ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(
        admin.browser, f"/admin/users/{user_id}/aliases", {"alias": alias}, token=token
    )


async def test_an_alias_is_added_audited_and_shown_with_the_mx_warning(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)  # adding an alias needs the step-up
    carol = admin.harness.add_user("carol@example.invalid")
    add_domain(admin.harness, "elsewhere.invalid")  # x2: the panel needs the domain's row
    good = await _add(admin, carol.user_id, "Sales@Example.Invalid")
    text = await good.text()
    assert good.status == 200 and "alias was added" in text and "Check your DNS" not in text
    assert _aliases(admin.harness) == ["sales@example.invalid"]
    far = await _add(admin, carol.user_id, "x@elsewhere.invalid")
    assert "Check your DNS" in await far.text()
    assert _aliases(admin.harness) == ["sales@example.invalid", "x@elsewhere.invalid"]
    assert [r.action for r in audit_rows(admin.harness)] == ["alias-add", "alias-add"]
    page = await (await admin.browser.get(f"/admin/users/{carol.user_id}")).text()
    assert "sales@example.invalid" in page and "Remove" in page


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "no-at",
        "a b@example.invalid",
        "<b>@example.invalid",
        "x@y@example.invalid",
        "a\x00b@example.invalid",
        "a\u2028b@example.invalid",
    ],
)
async def test_an_alias_with_odd_characters_is_refused(make_web: WebFactory, bad: str) -> None:
    admin = await make_ready_admin(make_web)
    carol = admin.harness.add_user("carol@example.invalid")
    response = await _add(admin, carol.user_id, bad)
    assert response.status == 422 and not _aliases(admin.harness)
    assert not audit_rows(admin.harness)


async def test_an_internationalised_alias_is_accepted(make_web: WebFactory) -> None:
    """RFC 6531: a local part may be UTF-8 (SMTPUTF8), so the panel takes it."""
    admin = await make_ready_admin(make_web)
    carol = admin.harness.add_user("carol@example.invalid")
    response = await _add(admin, carol.user_id, "é@example.invalid")
    assert response.status < 400
    assert "é@example.invalid" in _aliases(admin.harness)


async def test_an_address_in_use_cannot_become_an_alias_of_someone_else(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    carol = admin.harness.add_user("carol@example.invalid", aliases=["c@example.invalid"])
    dave = admin.harness.add_user("dave@example.invalid")
    for taken in ("carol@example.invalid", "C@example.invalid", admin.user.address):
        assert (await _add(admin, dave.user_id, taken)).status == 422
    assert _aliases(admin.harness) == ["c@example.invalid"] and carol.user_id


async def test_removing_works_only_on_the_accounts_own_alias(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    carol = admin.harness.add_user("carol@example.invalid", aliases=["c@example.invalid"])
    dave = admin.harness.add_user("dave@example.invalid")
    token = await admin.harness.csrf_token(admin.browser)
    wrong = await post(
        admin.browser,
        f"/admin/users/{dave.user_id}/aliases/remove",
        {"alias": "c@example.invalid"},
        token=token,
    )
    assert wrong.status == 422 and _aliases(admin.harness) == ["c@example.invalid"]
    primary = await post(
        admin.browser,
        f"/admin/users/{carol.user_id}/aliases/remove",
        {"alias": "carol@example.invalid"},
        token=token,
    )
    assert primary.status == 422
    right = await post(
        admin.browser,
        f"/admin/users/{carol.user_id}/aliases/remove",
        {"alias": "c@example.invalid"},
        token=token,
    )
    assert right.status == 303 and right.headers["Location"].endswith("?notice=alias-removed")
    assert not _aliases(admin.harness)
    assert [r.action for r in audit_rows(admin.harness)] == ["alias-remove"]


async def test_a_non_admin_and_a_missing_token_change_no_alias(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    carol = admin.harness.add_user("carol@example.invalid")
    bob = admin.harness.add_user("bob@example.invalid")
    theirs = admin.harness.browser(bob)
    token = await admin.harness.csrf_token(theirs)
    denied = await post(
        theirs, f"/admin/users/{carol.user_id}/aliases", {"alias": "z@example.invalid"}, token=token
    )
    assert denied.status == 404
    bare = await admin.browser.post(
        f"/admin/users/{carol.user_id}/aliases",
        data={"alias": "z@example.invalid"},
        allow_redirects=False,
    )
    assert bare.status == 403 and not _aliases(admin.harness)


async def test_an_alias_in_a_domain_with_no_row_is_refused_with_a_link_to_add_the_domain(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    carol = admin.harness.add_user("carol@example.invalid")
    for typed in ("x@nodomain.invalid", "X@NoDomain.Invalid"):
        response = await _add(admin, carol.user_id, typed)
        text = await response.text()
        assert response.status == 422 and "mail domains" in text
        assert 'href="/admin/domains"' in text and "Add the domain" in text
    assert _aliases(admin.harness) == [] and not audit_rows(admin.harness)
    from pyexchangeserver.store.models import MailDomain

    with session_scope(admin.harness.factory) as session:
        assert not list(
            session.scalars(select(MailDomain).where(MailDomain.name == "nodomain.invalid"))
        )


async def test_the_alias_form_offers_the_servers_domains_and_joins_the_address(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    carol = admin.harness.add_user("carol@example.invalid")
    add_domain(admin.harness, "elsewhere.invalid")
    page = await (await admin.browser.get(f"/admin/users/{carol.user_id}")).text()
    assert 'name="alias_local"' in page and 'name="alias_domain"' in page
    picked = page[page.index('name="alias_domain"') :]
    picked = picked[: picked.index("</select>")]
    assert "example.invalid" in picked and "elsewhere.invalid" in picked
    token = await admin.harness.csrf_token(admin.browser)
    response = await post(
        admin.browser,
        f"/admin/users/{carol.user_id}/aliases",
        {"alias_local": "sales", "alias_domain": "elsewhere.invalid"},
        token=token,
    )
    assert response.status == 200
    assert _aliases(admin.harness) == ["sales@elsewhere.invalid"]
