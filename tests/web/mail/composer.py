"""A browser tab with the composer open: the shipped ``compose.js`` on the panel the server sent, in
the small DOM of ``composer_dom.cjs``. Its requests are made on the real server. A test can hold one
(``hold``), lose its answer (``lose``) or keep it from arriving (``offline``), and look at what is
stored and sent."""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from aiohttp import FormData
from lxml import html as lxml_html

from pyexchangeserver.web.core.static import STATIC_ROOT

from ..harness import ORIGIN, WebHarness
from ..jsrunner import NODE

SCRIPT = STATIC_ROOT / "js" / "compose.js"
SAVE = "/mail/compose/save"
ATTACH = "/mail/compose/attach"
REMOVE = "/mail/compose/attach/remove"
SEND = "/mail/compose/send"
SCHEDULE = "/mail/compose/schedule"
DISCARD = "/mail/compose/discard"
SUGGEST = "/mail/compose/suggest"


def _tree(element: Any) -> list[Any]:
    children: list[Any] = [element.text] if element.text else []
    for child in element:
        if isinstance(child.tag, str):
            children.append(_tree(child))
        if child.tail:
            children.append(child.tail)
    return [element.tag, dict(element.attrib), children]


class Request:
    """A request of the page. ``fields`` is what it says (the first value of each field)."""

    def __init__(self, number: int, record: dict[str, Any]) -> None:
        self.id = number
        self.path, _, self.query = record["url"].partition("?")
        self.kind: str = record["kind"]
        self.headers: dict[str, str] = record["headers"]
        self.body: str | None = record.get("body")
        self.keepalive: bool = record.get("keepalive", False)
        self.parts: list[list[Any]] = record.get("fields", [])
        if self.kind == "upload":
            self.fields = {k: v["name"] if isinstance(v, dict) else v for k, v in self.parts}
        else:
            posted = parse_qs(self.body or "", keep_blank_values=True)
            self.fields = {k: v[0] for k, v in posted.items()}
        #: The server's answer, once the request has been performed.
        self.answer: dict[str, Any] | None = None

    @property
    def json(self) -> dict[str, Any]:
        assert self.answer is not None, f"{self.path} was not answered"
        return json.loads(self.answer["text"])


class Composer:
    def __init__(self, harness: WebHarness, engine: str) -> None:
        self.harness = harness
        self.engine = engine
        #: Every request the page made, in order (those for suggestions left out).
        self.requests: list[Request] = []
        #: The paths whose requests stay with the test (``held``), and those whose next answer is
        #: lost after the server did the work, or whose next request never arrives.
        self.hold: set[str] = set()
        self.lose: list[str] = []
        self.offline: list[str] = []
        self.held: list[Request] = []
        self.contents: dict[str, bytes] = {}
        self.state: dict[str, Any] = {}

    def __getattr__(self, name: str) -> Any:
        """``page.status``, ``page.files``, ``page.toasts`` ...: what the page shows now."""
        try:
            return self.__dict__["state"][name]
        except KeyError:
            raise AttributeError(name) from None

    # -- the page ---------------------------------------------------------------------------------

    async def start(self, query: str) -> None:
        response = await self.harness.client.get(f"/mail/compose{query and '?' + query}")
        assert response.status == 200, response.status
        tree = _tree(lxml_html.document_fromstring(await response.text()))
        with tempfile.NamedTemporaryFile("w", suffix=".json") as page:
            json.dump({"tree": tree, "script": str(SCRIPT), "engine": self.engine}, page)
            page.flush()
            assert NODE is not None
            self.process = await asyncio.create_subprocess_exec(
                NODE,
                str(Path(__file__).with_name("composer_dom.cjs")),
                page.name,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=32 * 1024 * 1024,
            )
            await self._until_idle()

    async def open_another(self, query: str = "") -> None:
        """Another message is begun in the same tab."""
        response = await self.harness.client.get(
            f"/mail/compose{query and '?' + query}", headers={"HX-Request": "true"}
        )
        (panel,) = lxml_html.fragments_fromstring(await response.text())
        await self._do("open", tree=_tree(panel))

    async def open_folder(self) -> None:
        """Another folder is opened: something else is put into ``<main>``."""
        await self._do("folder")

    async def quit(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 20)
        except TimeoutError:
            self.process.kill()
            await self.process.wait()

    async def _tell(self, **record: Any) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(record).encode() + b"\n")
        await self.process.stdin.drain()

    async def _until_idle(self) -> Any:
        assert self.process.stdout is not None and self.process.stderr is not None
        while True:
            line = await asyncio.wait_for(self.process.stdout.readline(), 60)
            assert line, (await self.process.stderr.read()).decode()[-3000:]
            record = json.loads(line)
            assert "broken" not in record, record["broken"]
            if "done" in record:
                self.state = record["state"]
                return record["result"]
            await self._requested(record)

    async def _requested(self, record: dict[str, Any]) -> None:
        request = Request(record["request"], record)
        if request.path != SUGGEST:
            self.requests.append(request)
        if request.path in self.hold:
            self.held.append(request)
            await self._tell(reply=request.id, held=True)
        elif request.path in self.offline:
            self.offline.remove(request.path)
            await self._tell(reply=request.id, lost=True)
        else:
            await self.arrive(request)
            if request.path in self.lose:
                self.lose.remove(request.path)
                await self._tell(reply=request.id, lost=True)
            else:
                assert request.answer is not None
                await self._tell(reply=request.id, **request.answer)

    async def _do(self, command: str, **more: Any) -> Any:
        await self._tell(do=command, **more)
        return await self._until_idle()

    # -- the requests a test holds ----------------------------------------------------------------

    async def arrive(self, request: Request) -> None:
        """The server gets the request and does the work. The page has no answer yet."""
        if request.path == SUGGEST:
            response = await self.harness.client.get(f"{request.path}?{request.query}")
            request.answer = {"status": response.status, "text": await response.text()}
            return
        data: Any = (request.body or "").encode()
        if request.kind == "upload":
            data = FormData(quote_fields=False)
            for name, value in request.parts:
                if isinstance(value, dict):
                    data.add_field(
                        name,
                        self.contents[value["token"]],
                        filename=value["name"].replace('"', "%22"),  # (as the browsers do)
                        content_type=value["type"] or "application/octet-stream",
                    )
                else:
                    data.add_field(name, value)
        response = await self.harness.client.post(
            request.path,
            data=data,
            headers={"Origin": ORIGIN, **request.headers},
            allow_redirects=False,
        )
        request.answer = {"status": response.status, "text": await response.text()}

    def waiting(self, path: str) -> Request:
        (request,) = [r for r in self.held if r.path == path]
        return request

    async def answer(self, path: str) -> None:
        """The page gets the answer to the request it waits for (the server gets it first, if it
        had not yet)."""
        request = self.waiting(path)
        if request.answer is None:
            await self.arrive(request)
        self.held.remove(request)
        assert request.answer is not None
        await self._do("answer", id=request.id, **request.answer)

    async def drop(self, path: str) -> None:
        """The connection breaks: the page never gets an answer."""
        request = self.waiting(path)
        self.held.remove(request)
        await self._do("answer", id=request.id, lost=True)

    async def progress(self, path: str, loaded: int, total: int) -> None:
        await self._do("progress", id=self.waiting(path).id, loaded=loaded, total=total)

    # -- what a person does -----------------------------------------------------------------------

    async def write(self, html: str) -> None:
        await self._do("write", html=html)

    async def to(self, text: str, field: str = "to") -> None:
        await self._do("fill", selector=f"#compose-{field}", text=text)
        await self._do("key", selector=f"#compose-{field}", key="Enter")

    async def type(self, text: str, field: str = "to") -> None:
        """Key by key, and so fast that the suggestions for it have not been asked for yet."""
        await self._do("type", selector=f"#compose-{field}", text=text)

    async def compose(self, *steps: str, taken: str | None, field: str = "to", **key: Any) -> None:
        """An input method puts a word together in ``steps``, and Enter takes it over (``key``: what
        the browser says of that key)."""
        await self._do(
            "compose", selector=f"#compose-{field}", steps=list(steps), taken=taken, more=key
        )

    async def paste(self, text: str, field: str = "to") -> None:
        await self._do("paste", selector=f"#compose-{field}", text=text)

    async def paste_html(self, html: str) -> None:
        """Something is pasted into the message."""
        nodes = lxml_html.fragments_fromstring(html)
        tree = [node if isinstance(node, str) else _tree(node) for node in nodes]
        await self._do("pasteHtml", html=html, tree=tree)

    async def subject(self, text: str) -> None:
        await self._do("fill", selector="#compose-subject", text=text)

    async def press(self, name: str) -> None:
        """A button of the panel: ``send``, ``save``, ``close``, ``later``, ``keep`` ..."""
        await self._do("press", selector=f'[data-compose="{name}"]')

    async def format(self, name: str) -> None:
        """A button of the format bar: ``bold``, ``bullets``, ``quote`` ..."""
        await self._do("press", selector=f'[data-fmt="{name}"]')

    async def cursor_in(self, *tags: str) -> None:
        """The cursor is put into text of the message that has these formats (``B``, ``UL`` ...)."""
        await self._do("cursorIn", tags=list(tags))

    async def tap(self, name: str) -> None:
        """The same with a finger, on a phone: the focus stays in the message."""
        await self._do("tap", selector=f'[data-compose="{name}"]')

    async def key(self, name: str, selector: str | None = None, **more: Any) -> bool:
        """Whether the page left the key to the browser."""
        return await self._do("key", selector=selector, key=name, more=more)

    async def choose(self, name: str) -> None:
        """The answer to "Save this message as a draft?": ``save``, ``discard`` or ``cancel``."""
        await self._do("press", selector=f'[data-choice="{name}"]')

    async def schedule(self, when: str) -> None:
        await self.press("later")
        await self._do("fill", selector="#compose-later-when", text=when)
        await self._do("press", selector='[data-later="go"]')

    async def attach(self, *files: tuple[str, bytes], kind: str = "text/plain") -> None:
        chosen = []
        for name, content in files:
            token = f"file {len(self.contents)}"
            self.contents[token] = content
            chosen.append({"token": token, "name": name, "size": len(content), "type": kind})
        await self._do("attach", files=chosen)

    async def take_off(self, name: str, nth: int = 0) -> None:
        await self._do("takeOff", name=name, nth=nth)

    async def click_away(self) -> None:
        await self._do("away")

    async def other_window(self) -> None:
        """The user goes to another window; this one is still on the screen."""
        await self._do("otherWindow")

    async def tick(self, seconds: float) -> None:
        await self._do("tick", ms=int(seconds * 1000))

    async def back(self, *, phone: bool) -> None:
        """The browser's Back, which puts another list or message beside the panel. On a phone the
        panel covers it."""
        await self._do("back", narrow=phone)

    async def look(self, *, away: bool = False) -> None:
        """The page is on the screen again, or (``away``) out of sight: another tab, a locked
        phone."""
        await self._do("look_at", visible=not away)

    async def leave(self, *, stay: bool = False) -> bool:
        """The tab is closed, or goes to another page: whether the browser asks first."""
        return await self._do("leave", stay=stay)

    # -- what happened ----------------------------------------------------------------------------

    def posted(self, *paths: str) -> list[Request]:
        return [r for r in self.requests if not paths or r.path in paths]

    @property
    def steps(self) -> list[str]:
        """The requests so far, by the last word of their paths: ``["save", "attach", "send"]``."""
        return [r.path.rpartition("/")[2] for r in self.requests]

    @property
    def attached(self) -> list[str]:
        """The files the panel shows as being in the draft."""
        return [f["name"] for f in self.files if f["number"] is not None and not f["failed"]]


@asynccontextmanager
async def composer(
    harness: WebHarness, query: str = "", *, engine: str = "chromium"
) -> AsyncIterator[Composer]:
    """The composer open in a tab: ``query`` is what the page asks for (``draft=5``,
    ``forward=7``); ``engine`` is ``chromium``, ``webkit``, or ``safari`` for WebKit as it is on a
    Mac, where a pressed button does not take the focus."""
    page = Composer(harness, engine)
    await page.start(query)
    try:
        yield page
    finally:
        await page.quit()
