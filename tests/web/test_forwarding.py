"""Settings -> Forwarded mail: the page, the add and remove forms, and what they refuse."""

from __future__ import annotations

from pyexchangeserver.config import Config
from pyexchangeserver.store import TrustedForwarder, session_scope
from pyexchangeserver.store.forwarders import add_forwarder, list_forwarders

from .harness import ORIGIN, WebFactory, WebHarness, dev_config, table_rows
from .helpers import assert_clean_markup, parse

PATH = "/settings/forwarding"


async def _post(harness: WebHarness, path: str, **data: str):  # noqa: ANN202
    token = await harness.csrf_token(harness.client)
    return await harness.client.post(
        path, data={"csrf_token": token, **data}, headers={"Origin": ORIGIN}, allow_redirects=False
    )


def _held(harness: WebHarness) -> list[str]:
    assert harness.user is not None
    with session_scope(harness.factory) as session:
        return list_forwarders(session, harness.user.user_id)


async def test_the_settings_page_links_to_the_section(make_web: WebFactory) -> None:
    harness = await make_web()
    text = await (await harness.client.get("/settings")).text()
    tree = parse(text)
    assert tree.xpath('//a[@href="/settings/forwarding"]')
    assert "Forwarded mail" in text
    assert_clean_markup(text)


async def test_the_page_lists_the_addresses(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    with session_scope(harness.factory) as session:
        add_forwarder(session, harness.user.user_id, "forwarder@outlook.com", limit=20)
    response = await harness.client.get(PATH)
    text = await response.text()
    assert response.status == 200
    tree = parse(text)
    assert "forwarder@outlook.com" in text
    (form,) = tree.xpath(f'//form[@action="{PATH}/remove"]')
    assert form.xpath('.//input[@name="csrf_token"]')
    assert form.xpath('.//input[@name="address"]/@value') == ["forwarder@outlook.com"]
    assert tree.xpath(f'//form[@action="{PATH}"]//input[@name="address"]')
    assert "Gmail" in text and "Outlook.com" in text
    assert_clean_markup(text)


async def test_add_then_remove(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await _post(harness, PATH, address="  Forwarder@Outlook.com ")
    assert response.status == 303 and response.headers["Location"] == PATH
    assert _held(harness) == ["forwarder@outlook.com"]
    again = await _post(harness, PATH, address="forwarder@outlook.com")  # a duplicate: a no-op
    assert again.status == 303 and _held(harness) == ["forwarder@outlook.com"]
    gone = await _post(harness, f"{PATH}/remove", address="forwarder@outlook.com")
    assert gone.status == 303 and _held(harness) == []


async def test_a_post_without_the_csrf_token_is_refused(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await harness.client.post(
        PATH, data={"address": "forwarder@outlook.com"}, headers={"Origin": ORIGIN}
    )
    assert response.status == 403
    assert table_rows(harness, TrustedForwarder) == []


async def test_an_unsupported_domain_is_a_422_with_the_reason(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await _post(harness, PATH, address="someone@example.org")
    text = await response.text()
    assert response.status == 422
    (error,) = parse(text).xpath('//*[contains(@class, "form-error")]')
    assert "not supported" in error.text_content() and "Gmail" in error.text_content()
    assert_clean_markup(text)
    assert _held(harness) == []


async def test_a_bad_address_is_a_422(make_web: WebFactory) -> None:
    harness = await make_web()
    for bad in ("", "no-at-sign", "a@@outlook.com", "x y@outlook.com", "<a@outlook.com>"):
        response = await _post(harness, PATH, address=bad)
        text = await response.text()
        assert response.status == 422, bad
        assert parse(text).xpath('//*[contains(@class, "form-error")]'), bad
    assert _held(harness) == []


async def test_at_most_twenty_addresses(make_web: WebFactory) -> None:
    harness = await make_web()
    for n in range(20):
        assert (await _post(harness, PATH, address=f"n{n}@outlook.com")).status == 303
    response = await _post(harness, PATH, address="n20@outlook.com")
    assert response.status == 422 and "20" in await response.text()
    assert len(_held(harness)) == 20
    assert (await _post(harness, PATH, address="n3@outlook.com")).status == 303  # held already


async def test_an_operator_domain_is_accepted_and_named(make_web: WebFactory) -> None:
    config: Config = dev_config(forwarder_providers=(("example.org", "mx.google.com"),))
    harness = await make_web(config=config)
    assert (await _post(harness, PATH, address="someone@example.org")).status == 303
    assert "example.org" in await (await harness.client.get(PATH)).text()
    assert _held(harness) == ["someone@example.org"]


async def test_each_user_sees_only_their_own(make_web: WebFactory) -> None:
    harness = await make_web()
    await _post(harness, PATH, address="mine@outlook.com")
    other = harness.add_user("bob@example.invalid")
    browser = harness.browser(other)
    text = await (await browser.get(PATH)).text()
    assert "mine@outlook.com" not in text
    token = await harness.csrf_token(browser)
    await browser.post(
        f"{PATH}/remove",
        data={"csrf_token": token, "address": "mine@outlook.com"},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    assert _held(harness) == ["mine@outlook.com"]
