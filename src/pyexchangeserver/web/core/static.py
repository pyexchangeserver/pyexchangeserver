"""Static files at content-hashed URLs: ``/static/<sha8>/css/tokens.css``.

Every file under ``web/static/`` is read once, when the web app is built (the "startup" hash):
its SHA-256 gives the URL segment, so a changed file is a new URL and the old one can be cached
for a year as ``immutable``. The bytes are kept in memory (a few hundred KB of CSS, JS and the
icon sprite) and served by dictionary lookup, so no request path ever reaches the file system
and there is nothing to traverse. A request whose digest segment is not the current hash of an
existing file is a plain 404.

Views build URLs with :func:`static_url`, which reads the process-wide :func:`default_static`
(the files cannot change while the process runs).
"""

from __future__ import annotations

import functools
import hashlib
import mimetypes
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web

#: The directory that ships with the package (and in the wheel).
STATIC_ROOT = Path(__file__).resolve().parent.parent / "static"

#: One year, ``immutable``: safe because the URL contains the file's hash.
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"

#: The route as registered, and the canonical form aiohttp (and so the access log) shows.
STATIC_ROUTE = "/static/{digest}/{path:.+}"
STATIC_CANONICAL = "/static/{digest}/{path}"

#: Hex characters of the SHA-256 used in the URL.
DIGEST_LENGTH = 8

_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".md": "text/plain; charset=utf-8",
}


def _content_type(path: Path) -> str:
    known = _CONTENT_TYPES.get(path.suffix.lower())
    if known is not None:
        return known
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "text/plain; charset=utf-8"


@dataclass(frozen=True, slots=True)
class Asset:
    """One static file as served."""

    path: str  # relative, ``/``-separated: ``css/tokens.css``
    digest: str  # the first DIGEST_LENGTH hex characters of the SHA-256
    body: bytes
    content_type: str

    @property
    def etag(self) -> str:
        return f'"{self.digest}"'


class StaticFiles:
    """The hashed files of one directory."""

    def __init__(self, root: Path = STATIC_ROOT) -> None:
        self.root = root
        self._assets: dict[str, Asset] = {}
        for file in sorted(p for p in root.rglob("*") if p.is_file()):
            body = file.read_bytes()
            relative = file.relative_to(root).as_posix()
            self._assets[relative] = Asset(
                path=relative,
                digest=hashlib.sha256(body).hexdigest()[:DIGEST_LENGTH],
                body=body,
                content_type=_content_type(file),
            )

    def __contains__(self, relative: str) -> bool:
        return relative in self._assets

    def paths(self) -> list[str]:
        return sorted(self._assets)

    def url(self, relative: str) -> str:
        """The hashed URL of ``css/tokens.css`` and the like; ``KeyError`` for a file that does
        not exist (a typo in a view must fail in its test, not 404 in the browser)."""
        asset = self._assets[relative]
        return f"/static/{asset.digest}/{asset.path}"

    def lookup(self, digest: str, relative: str) -> Asset | None:
        asset = self._assets.get(relative)
        return asset if asset is not None and asset.digest == digest else None

    async def handle(self, request: web.Request) -> web.StreamResponse:
        asset = self.lookup(request.match_info["digest"], request.match_info["path"])
        if asset is None:
            raise web.HTTPNotFound
        if request.headers.get("If-None-Match") == asset.etag:
            return web.Response(
                status=304,
                headers={"ETag": asset.etag, "Cache-Control": IMMUTABLE_CACHE_CONTROL},
            )
        return web.Response(
            body=asset.body,
            content_type=asset.content_type.split(";")[0],
            charset="utf-8" if "charset" in asset.content_type else None,
            headers={"ETag": asset.etag, "Cache-Control": IMMUTABLE_CACHE_CONTROL},
        )


@functools.cache
def default_static() -> StaticFiles:
    """The packaged static files, hashed once per process."""
    return StaticFiles()


def static_url(relative: str) -> str:
    """``/static/<sha8>/<relative>`` for a packaged static file."""
    return default_static().url(relative)
