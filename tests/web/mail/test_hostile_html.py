"""Audit mail-read R1 at the routes: hostile HTML is shown as text, never handed to the sanitizer.

(The guard itself is tested in ``tests/web/test_htmlguard.py``, the sanitizer's use of it in
``test_sanitize.py``.)
"""

from __future__ import annotations

from typing import Any

import pytest
from lxml import html as lxml_html

from pyexchangeserver.web.apps.mail import sanitize as sanitize_module

from .. import real_html
from .test_reader import reader


def refuse_nh3(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def refuse(markup: str, *args: Any, **kwargs: Any) -> str:
        calls.append(markup[:30])
        raise AssertionError("nh3 was given markup the guard refuses")

    monkeypatch.setattr(sanitize_module.nh3, "clean", refuse)
    return calls


async def test_a_deeply_nested_html_mail_is_shown_as_its_text_without_the_sanitizer(
    mail_web, monkeypatch: pytest.MonkeyPatch
) -> None:
    """250 KB of unclosed ``<i title=k>`` took 9-25 s of nh3 per open, twice (the reader counts
    remote images, the frame shows the body), and a reply a third time."""
    harness, mail = mail_web
    hostile = "".join(f'<i title="{k}">' for k in range(15_000)) + "the words that matter"
    mid = mail.deliver(subject="hi", sender="Mallory <m@attacker.example>", html=hostile)
    calls = refuse_nh3(monkeypatch)

    tree = await reader(harness, mid)
    assert tree.xpath("//iframe") and not tree.xpath("//div[@data-remote-bar]")

    response = await harness.client.get(f"/mail/message/{mid}/body")
    assert response.status == 200
    body = await response.text()
    assert "the words that matter" in body and "formatting was too complex" in body
    assert "<i " not in body and "<script" not in body

    reply = await harness.client.get(f"/mail/compose?reply={mid}")
    assert reply.status == 200
    initial = lxml_html.fromstring(await reply.text()).xpath('//textarea[@id="compose-initial"]')
    assert "the words that matter" in initial[0].text and "<i " not in initial[0].text
    assert not calls


async def test_a_newsletter_is_still_shown_as_html(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Sale", html=real_html.newsletter(60))
    body = await (await harness.client.get(f"/mail/message/{mid}/body")).text()
    assert "<table" in body and "formatting was too complex" not in body
