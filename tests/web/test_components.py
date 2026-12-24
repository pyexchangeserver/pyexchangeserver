"""The shared components (menu, sheet, segmented control, dialog, live pane) and the look tokens."""

from __future__ import annotations

import re

from pyexchangeserver.web.core.components.dialog import confirm_dialog
from pyexchangeserver.web.core.components.live import (
    changed_elsewhere_notice,
    live_pane,
    refresh_url,
)
from pyexchangeserver.web.core.components.menu import menu_item, menu_separator, popover_menu
from pyexchangeserver.web.core.components.segmented import Segment, segmented_control
from pyexchangeserver.web.core.components.sheet import SheetSection, settings_sheet
from pyexchangeserver.web.core.components.shell import (
    APPS,
    app_switcher,
    top_bar,
    user_menu,
)
from pyexchangeserver.web.core.render import render_to_string
from pyexchangeserver.web.core.static import STATIC_ROOT

from .helpers import assert_clean_markup, parse

CSS = STATIC_ROOT / "css"
TOKENS = (CSS / "tokens.css").read_text(encoding="utf-8")


def _clean(node) -> str:  # noqa: ANN001
    html = render_to_string(node)
    assert_clean_markup(f"<div>{html}</div>")
    return html


# --------------------------------------------------------------------------------------------
# Menus
# --------------------------------------------------------------------------------------------


def test_a_popover_menu_is_a_details_with_a_labelled_summary_and_red_destructive_items() -> None:
    html = _clean(
        popover_menu(
            "...",
            [
                menu_item("Reply", icon_name="reply", href="/reply"),
                menu_item("Flag", attrs={"hx-post": "/flag"}),
                menu_separator(),
                menu_item("Trash", icon_name="trash", danger=True, attrs={"hx-post": "/trash"}),
            ],
            label="More actions",
            end=True,
        )
    )
    tree = parse(f"<div>{html}</div>")
    (menu,) = tree.xpath("//details")
    assert "menu" in menu.get("class", "").split()
    assert menu.xpath("./summary/@aria-label") == ["More actions"]
    assert tree.xpath("//ul")[0].get("class") == "menu-list menu-list-end"
    assert tree.xpath('//a[@class="menu-item"]/@href') == ["/reply"]
    assert tree.xpath('//li[@role="separator"]')
    danger = tree.xpath('//*[contains(@class,"menu-item-danger")]')
    assert [d.get("hx-post") for d in danger] == ["/trash"]
    assert tree.xpath("//li")[-1].xpath('./button[contains(@class,"menu-item-danger")]')  # last


def test_the_apps_popover_is_a_grid_of_the_five_apps_behind_nine_dots() -> None:
    html = _clean(app_switcher(APPS[1]))
    tree = parse(f"<div>{html}</div>")
    assert tree.xpath("//summary/@aria-label") == ["Apps"]
    assert len(tree.xpath('//summary//span[@class="dots-grid"]/span')) == 9
    assert tree.xpath('//ul[@class="apps-grid"]//a/@href') == [a.href for a in APPS]
    assert tree.xpath('//a[@aria-current="page"]/@href') == ["/calendar"]
    for app in APPS:
        assert tree.xpath(f'//a[contains(@class,"app-{app.slug}")]//span[@class="app-tile-icon"]')


def test_the_account_menu_shows_who_is_signed_in_and_ends_with_sign_out_in_red() -> None:
    html = _clean(user_menu("alice@example.invalid", "tok"))
    tree = parse(f"<div>{html}</div>")
    assert tree.xpath('//span[@class="avatar"]')[0].text == "A"
    assert "alice@example.invalid" in html
    assert tree.xpath('//a[@href="/settings"]')
    (form,) = tree.xpath('//form[@action="/signout"]')
    assert form.xpath('.//input[@name="csrf_token"]/@value') == ["tok"]
    assert form.xpath('.//button[contains(@class,"menu-item-danger")]')
    assert tree.xpath("//ul/li")[-1].xpath("./form")  # destructive item last


def test_the_top_bar_shows_the_product_and_the_app_in_its_accent_colour() -> None:
    html = _clean(top_bar(APPS[0], username="a@example.invalid", csrf_token="t"))
    tree = parse(f"<div>{html}</div>")
    (home,) = tree.xpath('//a[@class="topbar-home"]')
    assert home.text_content() == "Webmail"
    assert home.xpath('.//img[@alt=""]/@src')[0].endswith("/mark.svg")
    assert [(a.get("href"), a.text) for a in tree.xpath('//a[@class="topbar-app"]')] == [
        ("/mail", "Mail")
    ]
    assert not tree.xpath('//a[@class="topbar-app"]') or "Apple" not in html


# --------------------------------------------------------------------------------------------
# Sheet, segmented control, dialog
# --------------------------------------------------------------------------------------------

SECTIONS = [
    SheetSection("account", "Account", "/settings/account", "user", "blue"),
    SheetSection("autoreply", "Auto-Reply", "/settings/auto-reply", "mail", "orange"),
]


def test_the_settings_sheet_is_a_two_column_modal_with_sections_as_links() -> None:
    html = _clean(
        settings_sheet("Mail settings", SECTIONS, "autoreply", "FORM", close_href="/mail")
    )
    tree = parse(f"<div>{html}</div>")
    (dialog,) = tree.xpath('//div[@role="dialog"]')
    assert dialog.get("aria-modal") == "true"
    assert dialog.get("aria-labelledby") == "sheet-title"
    assert [c.get("class") for c in dialog.xpath("./*")] == ["sheet-nav", "sheet-content"]
    assert tree.xpath('//a[@class="sheet-close"]/@href') == ["/mail"]
    assert tree.xpath('//a[@aria-current="page"]')[0].text_content().strip() == "Auto-Reply"
    assert tree.xpath('//*[@id="sheet-title"]')[0].text == "Auto-Reply"
    assert "FORM" in tree.xpath('//div[@class="sheet-content"]')[0].text_content()
    assert tree.xpath('//span[contains(@class,"tint-orange")]')


def test_the_segmented_control_marks_the_selected_segment() -> None:
    html = _clean(
        segmented_control(
            [
                Segment("Day", "day", href="/calendar?view=day"),
                Segment("Week", "week", href="/calendar?view=week", attrs={"hx-get": "/w"}),
                Segment("Month", "month"),
            ],
            "week",
            label="View",
        )
    )
    tree = parse(f"<div>{html}</div>")
    (group,) = tree.xpath('//div[@role="group"]')
    assert group.get("aria-label") == "View"
    assert tree.xpath('//a[@aria-current="true"]')[0].text == "Week"
    assert tree.xpath('//a[@aria-current="true"]/@hx-get') == ["/w"]
    assert len(tree.xpath("//a[@aria-current]")) == 1
    (button,) = tree.xpath("//button")
    assert button.get("aria-pressed") == "false" and button.get("type") == "button"


def test_the_confirmation_dialog_stacks_confirm_and_cancel_in_a_card() -> None:
    html = _clean(
        confirm_dialog(
            title="Delete this event?",
            text="This cannot be undone.",
            confirm_label="Delete",
            action="/calendar/event/9/delete",
            csrf_token="tok",
            cancel_href="/calendar",
            danger=True,
            fields={"change_number": "12"},
        )
    )
    tree = parse(f"<div>{html}</div>")
    (card,) = tree.xpath('//form[@role="alertdialog"]')
    assert card.get("action") == "/calendar/event/9/delete" and card.get("method") == "post"
    assert "dialog-card" in card.get("class", "").split(), "components.js sends such a form once"
    assert card.get("aria-labelledby") == "dialog-title"
    assert tree.xpath('//*[@id="dialog-title"]')[0].text == "Delete this event?"
    assert card.xpath('.//input[@name="csrf_token"]/@value') == ["tok"]
    assert card.xpath('.//input[@name="change_number"]/@value') == ["12"]
    (confirm,) = card.xpath('.//button[@type="submit"]')
    assert "dialog-button-danger" in confirm.get("class", "") and confirm.text == "Delete"
    (cancel,) = card.xpath(".//a[@data-dismiss]")
    assert cancel.get("href") == "/calendar" and cancel.text == "Cancel"
    assert tree.xpath("//div[@data-dismissable]")


def test_a_primary_dialog_button_is_blue_not_red() -> None:
    html = _clean(
        confirm_dialog(
            title="Send update?",
            text="2 invitees",
            confirm_label="Send",
            action="/x",
            csrf_token="t",
            cancel_href="/",
        )
    )
    assert "dialog-button-primary" in html and "dialog-button-danger" not in html


# --------------------------------------------------------------------------------------------
# Live pane
# --------------------------------------------------------------------------------------------


def test_a_live_pane_refetches_itself_on_the_stream_event_with_its_watermark() -> None:
    html = _clean(live_pane("mail-list", url="/mail/list?folder=5", watermark=42, content="ROWS"))
    tree = parse(f"<div>{html}</div>")
    (pane,) = tree.xpath('//div[@id="mail-list"]')
    assert pane.get("hx-get") == "/mail/list?folder=5&since=42"  # the watermark rides in the URL
    assert pane.get("hx-trigger") == "sse:changed"
    assert pane.get("hx-swap") == "outerHTML" and pane.get("hx-target") == "this"
    assert pane.get("hx-vals") is None  # htmx would hand it to every link inside the pane
    assert pane.get("data-watermark") == "42" and pane.get("data-live-pane") is not None
    assert "live-pane" in pane.get("class", "").split()
    assert "ROWS" in pane.text_content()


def test_the_changed_elsewhere_notice_is_hidden_until_live_js_shows_it() -> None:
    html = _clean(changed_elsewhere_notice(reload_url="/mail/list", target_id="mail-list"))
    tree = parse(f"<div>{html}</div>")
    (notice,) = tree.xpath("//div[@data-changed-elsewhere]")
    assert notice.get("hidden") is not None and notice.get("role") == "status"
    (button,) = notice.xpath(".//button")
    assert button.get("hx-get") == "/mail/list" and button.get("hx-target") == "#mail-list"
    assert button.get("hx-vals") is None  # Reload's URL has no `since`: it always renders


def test_a_live_panes_notice_reloads_the_pane_itself() -> None:
    html = render_to_string(live_pane("p", url="/p", watermark=1, content="x"))
    tree = parse(f"<div>{html}</div>")
    assert tree.xpath('//div[@id="p"]//div[@data-changed-elsewhere]//button/@hx-target') == ["#p"]


# --------------------------------------------------------------------------------------------
# Shared theme and selection rules
# --------------------------------------------------------------------------------------------


def _blocks() -> tuple[str, str]:
    """``(light, dark)``: the first ``:root`` block and the one inside the dark media query."""
    light = TOKENS[TOKENS.index(":root {") : TOKENS.index("@media (prefers-color-scheme: dark)")]
    dark_start = TOKENS.index("@media (prefers-color-scheme: dark)")
    dark = TOKENS[dark_start : TOKENS.index(".app-mail {", dark_start)]
    return light, dark


def test_the_surface_and_text_tokens_have_a_dark_value() -> None:
    light, dark = _blocks()
    for token in (
        "--bg-topbar",
        "--border-input",
        "--bg-content",
        "--bg-sidebar",
        "--bg-raised",
        "--bg-hover",
        "--bg-selected",
        "--bg-search",
        "--bg-track",
        "--bg-segment",
        "--text",
        "--text-secondary",
        "--text-tertiary",
        "--separator",
        "--backdrop",
        "--shadow",
        "--accent-blue",
        "--danger",
    ):
        assert re.search(rf"{re.escape(token)}:", light), f"{token} has no light value"
        assert re.search(rf"{re.escape(token)}:", dark), f"{token} has no dark value"


def test_every_variable_the_stylesheets_use_is_defined() -> None:
    defined = set(
        re.findall(
            r"(--[a-z0-9-]+)\s*:", "".join(p.read_text(encoding="utf-8") for p in CSS.glob("*.css"))
        )
    )
    for path in CSS.glob("*.css"):
        for name in re.findall(r"var\((--[a-z0-9-]+)\)", path.read_text(encoding="utf-8")):
            assert name in defined, f"{path.name} uses {name}, which nothing defines"


def test_app_colours_and_selection_follow_the_theme() -> None:
    light, dark = _blocks()
    assert "--app-mail: var(--accent-blue)" in light
    for theme in (light, dark):
        accents = re.findall(
            r"--(?:accent-blue|app-(?:contacts|calendar|reminders|notes)): (#[a-f0-9]+)", theme
        )
        assert len(set(accents)) == 5
    for app in APPS:
        assert f".app-{app.slug} {{ --accent: var(--app-{app.slug}); }}" in TOKENS
    for border in ("--border-topbar", "--border-sidebar"):
        assert f"{border}: var(--separator)" in light
    assert "--select-fill: var(--accent-soft)" in TOKENS
    assert "--select-text: var(--text)" in TOKENS


def test_the_calendar_palette_is_the_seven_measured_colours() -> None:
    light, _ = _blocks()
    palette = dict(re.findall(r"--cal-(\w+): (rgb\([^)]*\))", light))
    assert palette == {
        "red": "rgb(255, 45, 85)",
        "orange": "rgb(255, 149, 0)",
        "yellow": "rgb(255, 204, 0)",
        "green": "rgb(101, 219, 57)",
        "blue": "rgb(52, 170, 220)",
        "purple": "rgb(204, 115, 225)",
        "brown": "rgb(162, 132, 94)",
    }


def test_the_panes_have_bounded_fluid_widths_and_collapse_on_phones() -> None:
    assert "--sidebar-width: clamp(204px, 17vw, 256px)" in TOKENS
    assert "--list-width: clamp(294px, 26vw, 400px)" in TOKENS
    assert "body.app-calendar { --sidebar-width: clamp(" in TOKENS
    assert "body.app-reminders { --sidebar-width: clamp(" in TOKENS
    assert "body.app-notes { --list-width: clamp(" in TOKENS
    shell = (CSS / "shell.css").read_text(encoding="utf-8")
    assert "@media (max-width: 860px)" in shell
    assert ".panes { grid-template-columns: minmax(0, 1fr); }" in shell


def test_the_shell_stylesheet_has_the_component_rules() -> None:
    shell = (CSS / "shell.css").read_text(encoding="utf-8")
    for selector in (
        ".topbar",
        ".menu-list",
        ".menu-item-danger",
        ".apps-grid",
        ".dots-grid",
        ".avatar",
        ".sidebar-item",
        ".list-row",
        ".segmented",
        ".segment",
        ".sheet",
        ".sheet-nav",
        ".dialog-card",
        ".dialog-button-danger",
        ".changed-elsewhere",
    ):
        assert selector in shell, selector
    assert "--topbar-height: 62px" in TOKENS
    assert "border-radius: var(--radius-m)" in shell  # 10 px selected rows


def test_a_live_pane_does_not_pass_its_htmx_attributes_down_to_its_content() -> None:
    """A link inside a live pane must not inherit the pane's hx-target/hx-swap/hx-vals (htmx
    inherits attributes): seen in the browser, a Contacts row swapped out the card pane."""
    from pyexchangeserver.web.core.components.live import live_pane

    html = str(live_pane("pane-x", url="/x", watermark=7, content="row"))
    assert 'hx-disinherit="*"' in html


def test_refresh_url_puts_since_last_and_replaces_an_old_one() -> None:
    assert refresh_url("/x", 7) == "/x?since=7"
    assert refresh_url("/x?a=1&b=", 7) == "/x?a=1&b=&since=7"
    assert refresh_url("/x?since=3&a=1", 7) == "/x?a=1&since=7"
    assert refresh_url("/x?q=a%26b", 7) == "/x?q=a%26b&since=7"


def test_a_live_pane_reload_button_asks_without_since() -> None:
    tree = parse(f"<div>{live_pane('p', url='/x?a=1', watermark=7, content='c')}</div>")
    (button,) = tree.xpath('//div[@id="p"]//button[@hx-get]')
    assert button.get("hx-get") == "/x?a=1"
