"""Static files at content-hashed URLs, the vendored-file ledger, and the calendar grid classes."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from pyexchangeserver.web.core.static import (
    DIGEST_LENGTH,
    STATIC_ROOT,
    StaticFiles,
    default_static,
    static_url,
)

from .harness import WebFactory

VENDOR = STATIC_ROOT / "vendor"
VENDOR_MD = STATIC_ROOT / "VENDOR.md"


def test_the_digest_is_the_start_of_the_sha256(tmp_path: Path) -> None:
    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "a.css").write_bytes(b"body{}")
    static = StaticFiles(tmp_path)
    digest = hashlib.sha256(b"body{}").hexdigest()[:DIGEST_LENGTH]
    assert DIGEST_LENGTH == 8
    assert static.url("css/a.css") == f"/static/{digest}/css/a.css"
    assert static.paths() == ["css/a.css"]


def test_a_changed_file_is_a_new_url(tmp_path: Path) -> None:
    (tmp_path / "a.js").write_bytes(b"one")
    first = StaticFiles(tmp_path).url("a.js")
    (tmp_path / "a.js").write_bytes(b"two")
    assert StaticFiles(tmp_path).url("a.js") != first


def test_an_unknown_file_has_no_url(tmp_path: Path) -> None:
    with pytest.raises(KeyError):
        StaticFiles(tmp_path).url("css/missing.css")


async def test_every_packaged_static_file_is_served_at_its_hashed_url(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    static = default_static()
    assert {"css/tokens.css", "css/grid.css", "css/shell.css", "js/app.js"} <= set(static.paths())
    for relative in static.paths():
        response = await harness.client.get(static.url(relative))
        assert response.status == 200, relative
        body = await response.read()
        assert body == (STATIC_ROOT / relative).read_bytes()
        assert static.url(relative).split("/")[2] == hashlib.sha256(body).hexdigest()[:8]
        assert response.headers["Cache-Control"] == "public, max-age=31536000, immutable"
        assert response.headers["ETag"] == f'"{static.url(relative).split("/")[2]}"'


async def test_content_types(make_web: WebFactory) -> None:
    harness = await make_web()
    expected = {
        "css/tokens.css": "text/css",
        "js/app.js": "text/javascript",
        "vendor/lucide-sprite-1.59.0.svg": "image/svg+xml",
    }
    for relative, content_type in expected.items():
        response = await harness.client.get(static_url(relative))
        assert response.content_type == content_type, relative


async def test_a_wrong_or_missing_digest_is_a_404(make_web: WebFactory) -> None:
    harness = await make_web()
    good = static_url("css/tokens.css")
    assert (await harness.client.get(good.replace(good.split("/")[2], "deadbeef"))).status == 404
    assert (await harness.client.get("/static/css/tokens.css")).status == 404
    assert (await harness.client.get("/static/")).status == 404
    # a file's hash is not valid for another file
    other = static_url("css/shell.css").split("/")[2]
    assert (await harness.client.get(f"/static/{other}/css/tokens.css")).status == 404


@pytest.mark.parametrize(
    "tail",
    ["../../../etc/passwd", "..%2f..%2fpyproject.toml", "%2e%2e/%2e%2e/config.py",
     "css/../../config.py", "css//tokens.css", "/etc/passwd", "css/tokens.css/"],
)  # fmt: skip
async def test_no_path_leads_out_of_the_static_directory(make_web: WebFactory, tail: str) -> None:
    harness = await make_web()
    digest = static_url("css/tokens.css").split("/")[2]
    response = await harness.client.get(f"/static/{digest}/{tail}")
    assert response.status == 404


async def test_a_conditional_request_gets_304(make_web: WebFactory) -> None:
    harness = await make_web()
    url = static_url("js/app.js")
    first = await harness.client.get(url)
    again = await harness.client.get(url, headers={"If-None-Match": first.headers["ETag"]})
    assert again.status == 304
    assert again.headers["Cache-Control"] == "public, max-age=31536000, immutable"
    assert again.headers["ETag"] == first.headers["ETag"]


async def test_head_works(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await harness.client.head(static_url("css/tokens.css"))
    assert response.status == 200 and await response.read() == b""


# --------------------------------------------------------------------------------------------
# VENDOR.md
# --------------------------------------------------------------------------------------------


def _ledger() -> dict[str, str]:
    """``{file name: sha256}`` from the table of VENDOR.md."""
    rows: dict[str, str] = {}
    for line in VENDOR_MD.read_text(encoding="utf-8").splitlines():
        match = re.match(r"\|\s*`([^`]+)`\s*\|.*\|\s*`([0-9a-f]{64})`\s*\|\s*$", line)
        if match:
            rows[match.group(1)] = match.group(2)
    return rows


def test_vendor_md_lists_every_vendored_file_with_the_sha256_it_has_on_disk() -> None:
    ledger = _ledger()
    on_disk = {p.name: p for p in VENDOR.iterdir() if p.is_file()}
    assert on_disk, "no vendored files found"
    assert set(ledger) == set(on_disk), "VENDOR.md and vendor/ differ"
    for name, path in on_disk.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == ledger[name], name


def test_every_vendored_library_has_a_licence_text() -> None:
    licences = {p.name for p in (VENDOR / "licenses").iterdir()}
    assert licences >= {
        "htmx.LICENSE",
        "htmx-ext-sse.LICENSE",
        "squire.LICENSE",
        "dompurify.LICENSE",
        "lucide.LICENSE",
    }


# --------------------------------------------------------------------------------------------
# grid.css
# --------------------------------------------------------------------------------------------


def _rules(css: str) -> dict[str, str]:
    """``{selector: declarations}`` of the top-level rules (not the @media block)."""
    top = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", css)
    top = re.sub(r"/\*.*?\*/", "", top, flags=re.DOTALL)
    return {
        selector.strip(): " ".join(body.split())
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", top)
    }


def test_grid_css_has_the_placement_classes_of_the_spec() -> None:
    rules = _rules((STATIC_ROOT / "css" / "grid.css").read_text(encoding="utf-8"))
    for n in range(1, 97):
        assert rules[f".r-{n}"] == f"grid-row-start: {n};"
        assert rules[f".s-{n}"] == f"grid-row-end: span {n};"
    assert f".r-{97}" not in rules and f".s-{97}" not in rules and ".r-0" not in rules
    for n in range(1, 7):
        for k in range(1, n + 1):
            width = 60 // n
            assert rules[f".c-{k}-{n}"] == f"grid-column: {(k - 1) * width + 1} / span {width};"
    assert ".c-1-7" not in rules
    assert "repeat(60" in rules[".cal-grid"] and "repeat(96" in rules[".cal-grid"]


def test_grid_css_columns_tile_a_row_exactly() -> None:
    # Column K of N starts where K-1 ended and the last one ends at 61: no gap, no overlap.
    rules = _rules((STATIC_ROOT / "css" / "grid.css").read_text(encoding="utf-8"))
    for n in range(1, 7):
        edge = 1
        for k in range(1, n + 1):
            start, span = map(int, re.findall(r"\d+", rules[f".c-{k}-{n}"]))
            assert start == edge
            edge = start + span
        assert edge == 61


def test_grid_css_has_the_seven_calendar_colours_in_light_and_dark() -> None:
    css = (STATIC_ROOT / "css" / "grid.css").read_text(encoding="utf-8")
    colours = ["red", "orange", "yellow", "green", "blue", "purple", "brown"]
    rules = _rules(css)
    for colour in colours:
        assert f".cal-{colour}" in rules
        assert "--cal-colour" in rules[f".cal-{colour}"]
    dark = css[css.index("prefers-color-scheme: dark") :]
    for colour in colours:
        assert f".cal-{colour}" in dark
    assert len([s for s in rules if s.startswith(".cal-") and s != ".cal-grid"]) == 7


def test_tokens_css_has_the_design_tokens_in_light_and_dark() -> None:
    css = (STATIC_ROOT / "css" / "tokens.css").read_text(encoding="utf-8")
    for token in (
        "-apple-system, BlinkMacSystemFont",
        # measured on the iCloud.com web UI, light then dark
        "--bg-topbar: #f2f2f7",
        "--border-topbar: #e5e5ea",
        "--bg-topbar: #323236",
        "--border-topbar: #343436",
        "--topbar-height: 44px",
        "--bg-sidebar: #fbfbfd",
        "--border-sidebar: #d1d1d6",
        "--bg-sidebar: #1c1c1e",
        "--bg-content: #1c1c1e",
        "--accent-blue: #0071e3",
        "--accent-blue: #009aff",
        "--text: rgba(0, 0, 0, 0.88)",
        "--text: rgba(255, 255, 255, 0.98)",
        "--bg-selected: rgba(116, 116, 128, 0.25)",
        "--bg-track: rgba(120, 120, 128, 0.12)",
        "rgba(0, 0, 0, 0.1)",
        "--app-mail: var(--accent-blue)",
        "--app-contacts: var(--accent-blue)",
        "--app-calendar: #e30000",
        "--app-reminders: #ff9500",
        "--app-notes: #e5b000",
        "--radius-m: 10px",
        "--radius-l: 12px",
        "@media (prefers-color-scheme: dark)",
    ):
        assert token in css, token


def test_no_stylesheet_or_script_fetches_anything_from_another_origin() -> None:
    for path in (STATIC_ROOT / "css").glob("*.css"):
        assert not re.search(r"https?://|@import", path.read_text(encoding="utf-8")), path.name
    for path in (STATIC_ROOT / "js").glob("*.js"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\bfetch\(\s*[\"']https?://|import\(\s*[\"']https?://", text), (
            path.name
        )


def test_every_static_file_is_tracked_so_it_ships_in_the_wheel() -> None:
    """hatch's wheel target takes every non-ignored file under ``src/pyexchangeserver``; a
    static file that .gitignore swallows would be missing from a deployed build."""
    import shutil
    import subprocess

    if shutil.which("git") is None or not (STATIC_ROOT.parents[3] / ".git").exists():
        pytest.skip("not a git checkout")
    files = [p for p in STATIC_ROOT.rglob("*") if p.is_file()]
    assert files
    for path in files:
        ignored = subprocess.run(  # noqa: S603
            ["git", "check-ignore", "-q", str(path)],  # noqa: S607
            cwd=STATIC_ROOT,
            check=False,
        )
        assert ignored.returncode == 1, f"{path} is git-ignored: it would not ship"
