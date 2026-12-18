"""The Access tab of one account (htpy): devices, sync, web sign-ins, two-step. Plain words on
what the person will notice. Device types and ids come from the client: escaped like any text."""

from __future__ import annotations

from collections.abc import Sequence
from zoneinfo import ZoneInfo

from htpy import Element, div, form, h2, p, strong, table, tbody, td, th, thead, tr
from htpy import input as html_input

from ....adminops.access import DeviceRow
from ....adminops.accounts import UserDetail
from ...core.dates import long_date
from .ui import banner, csrf, submit
from .users_views import tab_head, user_path


def _device_id(value: str) -> str:
    return value if len(value) <= 40 else value[:37] + "..."


def access_content(
    *,
    detail: UserDetail,
    devices: Sequence[DeviceRow],
    csrf_token: str,
    is_self: bool,
    zone: ZoneInfo,
    clock: str,
    notice: str | None = None,
    error: str | None = None,
    enrol_code: str | None = None,
) -> Element:
    row = detail.row

    def post(tail: str) -> str:
        return user_path(row.id, f"/access/{tail}")

    cards: list[Element] = [
        div(".admin-card")[
            h2["Phones and computers"],
            p(".admin-note")[
                "A device that is removed is not blocked. The next time it connects it sets "
                "itself up again and downloads the mailbox from the start, so they may see "
                "their phone busy syncing for a while. Use Disable on the Overview tab to "
                "keep someone out."
            ],
            table(".admin-table")[
                thead[tr[[th(scope="col")[h] for h in ("Type", "Device", "Last seen", "")]]],
                tbody[
                    [
                        tr[
                            td[d.device_type or "unknown"],
                            td[_device_id(d.device_id)],
                            td[long_date(d.last_seen, zone, clock=clock)],
                            td[
                                form(".admin-inline", method="post", action=post("devices/remove"))[
                                    csrf(csrf_token),
                                    html_input(type="hidden", name="device", value=str(d.id)),
                                    submit("Remove"),
                                ]
                            ],
                        ]
                        for d in devices
                    ]
                ],
            ]
            if devices
            else p(".admin-note")["No phone or computer is set up for this account."],
        ],
        form(".admin-card.admin-form", method="post", action=post("reset-sync"))[
            h2["Start sync again"],
            csrf(csrf_token),
            p[
                "Every phone, Mac and Outlook of this account throws away what it holds and "
                "downloads the mailbox again at its next sync. Nothing is lost on the server. "
                "They will see it busy for a while, longer for a big mailbox. Use it when a "
                "device is stuck."
            ],
            submit("Start sync again", danger=True),
        ],
    ]
    if is_self:
        cards.append(
            div(".admin-card")[
                h2["This is you"],
                p[
                    "You cannot sign yourself out or reset your own two-step here, so that "
                    "you cannot lock yourself out by mistake. Ask another admin."
                ],
            ]
        )
    else:
        cards += [
            form(".admin-card.admin-form", method="post", action=post("sessions/revoke"))[
                h2["Sign out of webmail"],
                csrf(csrf_token),
                p[
                    f"They have {detail.web_sessions} web sign-in(s) now. All of them end "
                    "at once and they must sign in again. Phones and Macs are not affected."
                ],
                submit("Sign out everywhere", danger=True),
            ],
            form(".admin-card.admin-form", method="post", action=post("two-step/reset"))[
                h2["Reset two-step sign-in"],
                csrf(csrf_token),
                p[
                    "Two-step is on for this account. Use this when they lost the phone and "
                    "the recovery codes."
                    if detail.two_step
                    else "Two-step is not on for this account. Nothing will change except "
                    "that their web sign-ins end."
                ],
                p[
                    "This signs them out of webmail and revokes all app passwords. They can "
                    "sign in with their account password and set up two-step again in Settings. "
                    "If this server requires two-step, they must set it up again."
                ],
                submit("Turn two-step off", danger=True),
            ],
        ]
    code_card = (
        div(".admin-card")[
            h2["One-time code for ", row.address],
            p[
                "This account is an admin, so it needs this code to set two-step up again "
                "(Settings, Two-step sign-in). ",
                strong["It is shown only now."],
                " It works once, for one hour. Give it to them yourself.",
            ],
            p(".dns-mono")[enrol_code],
        ]
        if enrol_code
        else None
    )
    return div(".admin-page")[
        tab_head(row, "access"), banner(notice), banner(error, error=True), code_card, *cards
    ]
