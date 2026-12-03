"""Aiohttp 3.14.1, the server's HTTP library, has 11 open advisories.

Attacker: an anonymous internet client through BunkerWeb to 8443 / 8444 (model 1), a signed-in
account (model 3), or a local process that reaches the listeners directly.

``uv.lock`` pins aiohttp 3.14.1 and multidict 6.7.1 (the live venv reports the same versions).
Checked 2026-10-24 against OSV (api.osv.dev, every locked package) and ``uvx pip-audit``: aiohttp
3.14.1 is in the affected range of 11 GHSA advisories, all fixed by 3.14.4; multidict 6.7.1 by one,
fixed in 6.9.1. What each means for how this server uses the library:

Can reach this server (fixed in aiohttp 3.14.4 unless noted):

* GHSA-2g87-pp6c-29x5 (HIGH, "multiple instances of excessive or unbounded memory/CPU use";
  CWE-770): a bundle of 11 fixes (OSV lists the commits). The ones on server paths this
  application uses: CPU that grows faster than the input when a request body is a long run of
  tiny concatenated gzip members (``ZLibDecompressor``, one call on 80,000 members = 1.5 MiB:
  2.6 s on 3.14.1, 2 ms on 3.14.4, which refuses more than 1024 members). Through the real EAS
  app, an AUTHENTICATED ``POST`` with ``Content-Encoding: gzip`` and that body answers 200 after
  0.35 s with event-loop stalls of ~110 ms on 3.14.1, and 400 after 0.1 s with no stall on
  3.14.4; without credentials the same request gets its 401 and no stall, because the handler
  reads no body before it authenticates, and the web client answers 415 to any compressed body.
  So a mailbox (model 3) can cost the shared event loop ~0.13 s per MiB it uploads. Also in the
  bundle: unbounded buffering of the bytes that follow a request carrying ``Upgrade`` (needs the
  proxy to forward ``Upgrade``, which nginx does not by default) and multipart base64 edge cases
  (the one streaming route, ``/mail/compose/attach``, is signed-in only). The rest are
  WebSocket and client-cookie fixes the server never exercises.
* GHSA-5wr8-gcqf-gqf3 (HIGH): no timeout while the request head is still arriving, so a peer that
  sends nothing holds its connection for ever. 8443 / 8444 sit behind nginx, which times that out;
  a local process or a container on the Docker bridge reaches them directly. The advisory's
  workaround is the reverse proxy.
* GHSA-mfx4-hv73-q22v (MODERATE, CWE-444, attack complexity high): request smuggling through the
  WebSocket-upgrade edge case of the HTTP parser; needs the proxy to pass ``Upgrade``.

Cannot reach it: GHSA-9xw5-w5jj-pvcg (multipart through ``Request.post()``: ``web/core/bodyguard``
answers 415 to multipart everywhere but the streaming attach route), GHSA-pqxq-w44r-73xw (the
pure-Python parser; the installed wheel uses the C parser), GHSA-f9xw-jh8m-3mwq (nothing reads
``request.scheme`` / ``secure``), GHSA-cq5v-8q36-5273 / -6cjc / -494j / -gx76 / -mq44 (client side:
the only ``ClientSession`` talks to the local rspamd; no WebSocket client), multidict
GHSA-54p9-h82j-f925 (items-view ``|`` and ``-`` on attacker maps; the code never uses them).
Dev-group packages with advisories (certifi, cryptography, oauthlib, urllib3, requests' stack) are
installed on the box by ``uv sync --frozen`` but imported by no server code path; mako 1.3.12
(GHSA-5639-2j2p-m4mx) is Windows-only and only runs inside ``alembic revision``.

Secure behaviour asserted here: the locked aiohttp and multidict are at or above the versions that
fix every advisory above. The fix is ``uv lock --upgrade-package aiohttp --upgrade-package
multidict`` (aiohttp 3.14.4 needs yarl >= 1.25.1, so the lock moves yarl too), then the local gate
and the EAS / EWS interop suites (this is the HTTP stack).
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.version import Version

LOCK = Path(__file__).resolve().parents[3] / "uv.lock"

#: package -> (first version that fixes everything listed, the advisories it fixes)
FIXED_IN = {
    "aiohttp": (
        "3.14.4",
        "GHSA-2g87-pp6c-29x5, GHSA-5wr8-gcqf-gqf3, GHSA-mfx4-hv73-q22v, GHSA-9xw5-w5jj-pvcg, "
        "GHSA-pqxq-w44r-73xw, GHSA-f9xw-jh8m-3mwq, GHSA-cq5v-8q36-5273, GHSA-6cjc-53gc-5rqm, "
        "GHSA-494j-54xm-rwp3, GHSA-gx76-c99x-2c96, GHSA-mq44-7p77-q5h7",
    ),
    "multidict": ("6.9.1", "GHSA-54p9-h82j-f925"),
}


def _locked() -> dict[str, str]:
    packages = tomllib.loads(LOCK.read_text(encoding="utf-8"))["package"]
    return {p["name"]: p["version"] for p in packages}


def test_ops8_the_locked_http_stack_has_no_known_advisory() -> None:
    locked = _locked()
    behind = {
        name: (locked[name], fixed, advisories)
        for name, (fixed, advisories) in FIXED_IN.items()
        if Version(locked[name]) < Version(fixed)
    }
    assert not behind, "locked versions with open advisories:\n  " + "\n  ".join(
        f"{name} {have} < {fixed}: {advisories}"
        for name, (have, fixed, advisories) in behind.items()
    )
