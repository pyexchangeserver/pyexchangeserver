"""Every htmx target, out-of-band swap, selection and in-page link a Mail page or fragment
carries names an element that exists (the orchestrator's browser check found a lane whose
``hx-target`` named an id that was not on the page: htmx then fails silently with
``htmx:targetError``, which no server-side status test can see).

Rules, per document: ``hx-target`` is ``this``, ``body``, ``closest <css>`` (an ancestor matches),
``find <css>`` (a descendant matches) or a CSS selector (an element of the page it is swapped into
matches); ``hx-swap-oob`` names ``<swap>:<css>`` (the element must exist) or ``true`` (the element
carries the id the response replaces); ``hx-select`` and ``hx-indicator`` are selectors of the
page; ``href="#..."`` names an id. A fragment is checked against the page it is swapped into (the
Inbox page) plus its own elements.
"""

from __future__ import annotations

import re

from lxml import html as lxml_html

from pyexchangeserver.store import SpecialFolder

SWAP_OOB_SELECTORS = (
    "outerHTML",
    "innerHTML",
    "beforebegin",
    "afterbegin",
    "beforeend",
    "afterend",
)


def _tree(markup: str):  # noqa: ANN202
    return lxml_html.fromstring(markup)


_COMPOUND = re.compile(
    r"(?P<tag>[a-zA-Z][\w-]*|\*)?(?P<rest>(?:[#.][\w-]+|\[[\w-]+(?:=[^\]]+)?\])*)$"
)
_PART = re.compile(r"#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:=([^\]]+))?\]")


def xpath_of(selector: str) -> str:
    """A CSS selector of tags, ``#id``, ``.class`` and ``[attr]`` / ``[attr=value]`` joined by
    descendant spaces, as XPath (the project has no ``cssselect``; this covers the views)."""
    steps = []
    for compound in selector.split():
        match = _COMPOUND.match(compound)
        assert match, f"a selector this test cannot read: {selector!r}"
        conditions = []
        for ident, klass, attr, value in _PART.findall(match.group("rest")):
            if ident:
                conditions.append(f'@id="{ident}"')
            elif klass:
                conditions.append(
                    f'contains(concat(" ", normalize-space(@class), " "), " {klass} ")'
                )
            elif value:
                conditions.append(f'@{attr}="{value.strip(chr(34))}"')
            else:
                conditions.append(f"@{attr}")
        steps.append((match.group("tag") or "*") + "".join(f"[{c}]" for c in conditions))
    return ".//" + "//".join(steps)


def _matches(root, selector: str) -> bool:  # noqa: ANN001
    return bool(root.xpath("//" + xpath_of(selector)[3:]))


def problems(fragment: str, *, page: str | None = None) -> list[str]:
    """What is wrong with the targets of ``fragment``, resolved in ``page`` (itself by default)."""
    own = _tree(fragment)
    context = [own] if page is None else [own, _tree(page)]
    found: list[str] = []

    def exists(selector: str) -> bool:
        return any(_matches(tree, selector) for tree in context)

    for element in own.iter():
        if not isinstance(element.tag, str):
            continue
        label = f"<{element.tag} id={element.get('id')!r} class={element.get('class')!r}>"
        target = element.get("hx-target")
        if target is not None:
            kind, _, rest = target.strip().partition(" ")
            if target.strip() in ("this", "body", "document", "window"):
                pass
            elif kind == "closest":
                if not any(
                    _matches_element(ancestor, rest) for ancestor in element.iterancestors()
                ) and not (_matches_element(element, rest)):
                    found.append(f"{label}: hx-target {target!r} has no such ancestor")
            elif kind == "find":
                if not element.xpath(xpath_of(rest)):
                    found.append(f"{label}: hx-target {target!r} has no such descendant")
            elif not exists(target):
                found.append(f"{label}: hx-target {target!r} is not on the page")
        for name in ("hx-select", "hx-indicator"):
            value = element.get(name)
            if value is not None and not exists(value):
                found.append(f"{label}: {name} {value!r} is not on the page")
        oob = element.get("hx-swap-oob")
        if oob is not None and oob not in ("true", ""):
            _swap, _, selector = oob.partition(":")
            if selector and not exists(selector):
                found.append(f"{label}: hx-swap-oob {oob!r} is not on the page")
        href = element.get("href")
        in_page = element.tag == "a" and href is not None and href.startswith("#") and len(href) > 1
        if in_page and not exists(href or ""):
            found.append(f"{label}: href {href!r} is not on the page")
    return found


def _matches_element(element, selector: str) -> bool:  # noqa: ANN001
    root = element.getroottree().getroot()
    return element in root.xpath(xpath_of(selector)) or element in root.xpath(
        "//" + xpath_of(selector)[3:]
    )


async def fetch(harness, path: str, *, htmx: bool = False) -> str:  # noqa: ANN001
    response = await harness.client.get(path, headers={"HX-Request": "true"} if htmx else {})
    assert response.status == 200, f"{path} answered {response.status}"
    return await response.text()


async def test_a_rotten_target_is_caught() -> None:
    bad = '<div><button hx-get="/x" hx-target="#nowhere">x</button><a href="#gone">y</a></div>'
    assert len(problems(bad)) == 2
    good = (
        '<div id="here"><button hx-get="/x" hx-target="closest #here">x</button>'
        '<a href="#here">y</a><i hx-get="/y" hx-target="body"></i></div>'
    )
    assert problems(good) == []
    assert problems('<b hx-get="/x" hx-target="#a">x</b>', page='<p id="a"></p>') == []


async def test_every_target_of_every_mail_page_and_fragment_exists(mail_web) -> None:
    harness, mail = mail_web
    inbox = mail.fid(SpecialFolder.INBOX)
    work = mail.new_folder("Work")
    first = mail.deliver(subject="One", message_id="<t1@t.invalid>")
    mail.deliver(subject="Two", message_id="<t2@t.invalid>", in_reply_to="<t1@t.invalid>")
    flagged = mail.deliver(subject="Three")
    mail.set_flag(flagged)
    binned = mail.deliver(subject="In trash", role=SpecialFolder.DELETED)
    mail.deliver(subject="Spam", role=SpecialFolder.JUNK)
    draft = mail.deliver(subject="A draft", role=SpecialFolder.DRAFTS)
    for _ in range(55):
        mail.deliver(subject="filler")
    trash = mail.fid(SpecialFolder.DELETED)
    junk = mail.fid(SpecialFolder.JUNK)

    base_page = await fetch(harness, f"/mail/folder/{inbox}")
    assert problems(base_page) == [], problems(base_page)

    pages = [
        "/mail",
        f"/mail/folder/{inbox}",
        f"/mail/folder/{inbox}/message/{first}",
        f"/mail/folder/{inbox}?q=filler",
        f"/mail/folder/{inbox}?q=filler&scope=all&field=subject",
        "/mail/folder/flagged",
        f"/mail/folder/{trash}",
        f"/mail/folder/{junk}",
        f"/mail/folder/{work}",
        f"/mail/folder/{mail.fid(SpecialFolder.DRAFTS)}/message/{draft}",
        f"/mail/move?folder={inbox}&mids={first}",
        f"/mail/confirm/delete?folder={trash}&mids={binned}",
        "/mail/confirm/empty?role=deleted",
        "/mail/folders/new",
        f"/mail/folders/{work}/rename",
        f"/mail/folders/{work}/move",
        f"/mail/folders/{work}/delete",
        "/mail/settings",
        "/mail/settings/viewing",
        "/mail/settings/composing",
        "/mail/compose",
        "/mail/compose?to=a@example.net",
        f"/mail/compose?reply={first}",
        f"/mail/compose?replyall={first}",
        f"/mail/compose?forward={first}",
        f"/mail/compose?draft={draft}",
    ]
    for path in pages:
        markup = await fetch(harness, path)
        assert problems(markup) == [], (path, problems(markup))

    fragments = [
        f"/mail/message/{first}",
        f"/mail/pane/list?folder={inbox}",
        f"/mail/pane/sidebar?folder={inbox}",
        f"/mail/pane/more?folder={inbox}&after=0.0",
        f"/mail/move?folder={inbox}&mids={first}",
        f"/mail/confirm/delete?folder={trash}&mids={binned}",
        "/mail/confirm/empty?role=junk",
        "/mail/folders/new",
        f"/mail/folders/{work}/rename",
        f"/mail/folders/{work}/move",
        f"/mail/folders/{work}/delete",
        "/mail/compose",
        f"/mail/compose?reply={first}",
        f"/mail/compose?forward={first}",
        f"/mail/compose?draft={draft}",
    ]
    for path in fragments:
        markup = await fetch(harness, path, htmx=True)
        if not markup.strip():
            continue
        wrapped = f"<div>{markup}</div>"
        assert problems(wrapped, page=base_page) == [], (path, problems(wrapped, page=base_page))
