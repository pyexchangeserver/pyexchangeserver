"""``app.js`` behaviour, run under node with a stub ``document`` (skipped without node)."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from .jsrunner import NO_RUNTIME, NODE

HARNESS = """
const fs = require("fs");
const listeners = {};
const config = JSON.parse(process.argv[1]);
const metas = {
  "csrf-token": config.csrf === null ? null : { content: config.csrf },
  "user-timezone": config.zone === null ? null : { content: config.zone },
};
const posts = [];
global.document = {
  addEventListener: (name, fn) => { listeners[name] = fn; },
  querySelector: (selector) => {
    const match = /^meta\\[name="(.+)"\\]$/.exec(selector);
    return match && match[1] in metas ? metas[match[1]] : null;
  },
};
global.fetch = (url, options) => {
  posts.push({ url, method: options.method, headers: options.headers, body: options.body });
  return Promise.resolve({ status: config.status });
};
eval(fs.readFileSync(process.argv[2], "utf8"));
const event = { detail: { headers: { "X-Other": "1" } } };
listeners["htmx:configRequest"](event);
setTimeout(() => {
  console.log(JSON.stringify({
    events: Object.keys(listeners),
    headers: event.detail.headers,
    posts,
    zone: metas["user-timezone"] && metas["user-timezone"].content,
  }));
}, 0);
"""


def _run(
    csrf: str | None, zone: str | None = "Europe/London", *, status: int = 204
) -> dict[str, Any]:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [
            NODE,
            "-e",
            HARNESS,
            json.dumps({"csrf": csrf, "zone": zone, "status": status}),
            str(STATIC_ROOT / "js" / "app.js"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env={**os.environ, "TZ": "Asia/Tokyo"},
    )
    return json.loads(result.stdout)


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_every_htmx_request_carries_the_csrf_token_from_the_meta_tag() -> None:
    out = _run("tok-123")
    assert out["events"] == ["htmx:configRequest"]  # nothing else yet
    assert out["headers"] == {"X-Other": "1", "X-CSRF-Token": "tok-123"}


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_without_the_meta_tag_no_header_is_added() -> None:
    assert _run(None)["headers"] == {"X-Other": "1"}


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_a_stored_zone_is_not_posted_again() -> None:
    assert _run("tok-123", "Europe/London")["posts"] == []


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
@pytest.mark.parametrize("zone", ["", None])
def test_without_a_stored_zone_the_browsers_zone_is_posted_once_with_the_csrf_header(
    zone: str | None,
) -> None:
    out = _run("tok-123", zone)
    (post,) = out["posts"]
    assert post["url"] == "/prefs/timezone"
    assert post["method"] == "POST"
    assert post["headers"]["X-CSRF-Token"] == "tok-123"
    assert post["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert post["body"] == "timezone=Asia%2FTokyo"  # the node process runs with TZ=Asia/Tokyo
    assert out["zone"] == ("Asia/Tokyo" if zone == "" else None)  # the meta is updated on 204


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_a_refused_zone_leaves_the_meta_empty() -> None:
    out = _run("tok-123", "", status=422)
    assert len(out["posts"]) == 1
    assert out["zone"] == ""


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_a_page_without_a_csrf_token_posts_nothing() -> None:
    assert _run(None, "")["posts"] == []
