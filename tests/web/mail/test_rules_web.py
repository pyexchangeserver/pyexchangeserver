"""Settings > Rules in webmail (docs/rules-editor.md: T1, T2, T10-T14, T17)."""

from __future__ import annotations

import json

from lxml import html as lxml_html
from sqlalchemy import select

from pyexchangeserver.rules.engine import template_ref
from pyexchangeserver.store import InboxRule, Item, Mailbox, SpecialFolder, User, session_scope
from pyexchangeserver.store.service import create_item, folder_by_role

from ..harness import ORIGIN, PASSWORD, add_totp, current_code
from ..helpers import alerts_in_forms, assert_clean_markup

BASE = "/mail/settings/rules"


async def post(harness, path, data=None, *, client=None, csrf=True):  # noqa: ANN001, ANN201
    client = client or harness.client
    headers = {"Origin": ORIGIN}
    if csrf:
        headers["X-CSRF-Token"] = await harness.csrf_token(client)
    return await client.post(path, data=data or {}, headers=headers, allow_redirects=False)


def rules(harness) -> list[InboxRule]:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        rows = list(
            session.scalars(
                select(InboxRule)
                .where(InboxRule.mailbox_id == harness.user.mailbox_id)
                .order_by(InboxRule.priority)
            )
        )
        for row in rows:
            session.expunge(row)
        return rows


def notices(harness, user=None) -> list[str]:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        inbox = folder_by_role(session, (user or harness.user).mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        return [
            (item.mime_blob or b"").decode()
            for item in session.scalars(select(Item).where(Item.folder_id == inbox.id))
        ]


BASIC = {
    "name": "Newsletters",
    "enabled": "1",
    "match": "conditions",
    "subject": "news\ndigest",
    "mark_read": "1",
}


def sending(**extra):  # noqa: ANN003, ANN201
    return {**BASIC, "forward": "away@example.net", **extra}


async def test_rules_section_and_empty_list(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    response = await harness.client.get(BASE)
    text = await response.text()
    assert response.status == 200 and "You have no rules" in text
    assert_clean_markup(text)
    tree = lxml_html.fromstring(text)
    assert tree.xpath('//h2[@id="sheet-title"]/text()') == ["Rules"]
    form = await harness.client.get(f"{BASE}/new")
    assert form.status == 200
    assert_clean_markup(await form.text())


async def test_create_edit_toggle_reorder_delete(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    saved = await post(harness, f"{BASE}/new", BASIC)
    assert saved.status == 303
    second = await post(harness, f"{BASE}/new", {**BASIC, "name": "Second"})
    assert second.status == 303
    first, other = rules(harness)
    assert (first.display_name, other.display_name) == ("Newsletters", "Second")
    assert json.loads(first.conditions_json)["predicate"] == "(subject:news OR subject:digest)"
    assert json.loads(first.actions_json) == [{"markRead": True}]
    listing = await (await harness.client.get(BASE)).text()
    assert "Newsletters" in listing and "Move Second up" in listing

    edited = await post(harness, f"{BASE}/{first.rule_id}", {**BASIC, "name": "Renamed"})
    assert edited.status == 303 and rules(harness)[0].display_name == "Renamed"

    assert (await post(harness, f"{BASE}/{first.rule_id}/disable")).status == 303
    assert rules(harness)[0].is_enabled is False
    assert (await post(harness, f"{BASE}/{first.rule_id}/enable")).status == 303
    assert rules(harness)[0].is_enabled is True

    assert (await post(harness, f"{BASE}/{other.rule_id}/up")).status == 303
    assert [r.display_name for r in rules(harness)] == ["Second", "Renamed"]
    assert (await post(harness, f"{BASE}/{other.rule_id}/delete")).status == 303
    assert [r.display_name for r in rules(harness)] == ["Renamed"]
    assert notices(harness) == []  # nothing here sends mail


async def test_sending_rule_needs_password(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    none = await post(harness, f"{BASE}/new", sending())
    assert none.status == 422 and rules(harness) == []
    wrong = await post(harness, f"{BASE}/new", sending(password="not the password"))
    assert wrong.status == 422 and rules(harness) == []
    assert "Nothing was saved" in await wrong.text()
    # the refusal sits in the form that shows the rule: Escape keeps that sheet open
    assert alerts_in_forms(await wrong.text()) == [True]
    ok = await post(harness, f"{BASE}/new", sending(password=PASSWORD))
    assert ok.status == 303
    (rule,) = rules(harness)
    assert json.loads(rule.actions_json) == [{"markRead": True}, {"forward": ["away@example.net"]}]
    (notice,) = notices(harness)
    assert "away@example.net" in notice and "webmail" in notice


async def test_a_sending_rule_made_in_webmail_is_told_to_the_admins(
    mail_web,  # noqa: ANN001
) -> None:
    harness, _ = mail_web
    admin = harness.add_user("root@example.invalid")
    with session_scope(harness.factory) as session:
        session.get_one(User, admin.user_id).is_admin = True
    assert (await post(harness, f"{BASE}/new", BASIC)).status == 303  # (sends nothing)
    assert notices(harness, admin) == []
    ok = await post(harness, f"{BASE}/new", sending(password=PASSWORD))
    assert ok.status == 303
    (notice,) = notices(harness, admin)
    assert f"Subject: Sending rule added or turned on: {harness.user.address}" in notice
    assert "away@example.net" in notice and "through webmail" in notice


async def test_confirmation_is_per_request(mail_web) -> None:  # noqa: ANN001
    """The password of one save does not carry over to the next (no session flag)."""
    harness, _ = mail_web
    await post(harness, f"{BASE}/new", sending(password=PASSWORD))
    again = await post(harness, f"{BASE}/new", sending(name="Other"))
    assert again.status == 422 and len(rules(harness)) == 1


async def test_rename_of_a_sending_rule_and_turning_it_off_need_no_password(
    mail_web,  # noqa: ANN001
) -> None:
    harness, _ = mail_web
    await post(harness, f"{BASE}/new", sending(password=PASSWORD))
    (rule,) = rules(harness)
    assert (await post(harness, f"{BASE}/{rule.rule_id}", sending(name="Renamed"))).status == 303
    assert (await post(harness, f"{BASE}/{rule.rule_id}/disable")).status == 303
    # changing where it forwards to, or turning it on, does
    changed = await post(harness, f"{BASE}/{rule.rule_id}", sending(forward="other@example.net"))
    assert changed.status == 422
    on = await post(harness, f"{BASE}/{rule.rule_id}", sending())
    assert on.status == 422 and rules(harness)[0].is_enabled is False


async def test_enable_endpoint_refuses_sending_rule(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    await post(harness, f"{BASE}/new", sending(password=PASSWORD))
    (rule,) = rules(harness)
    await post(harness, f"{BASE}/{rule.rule_id}/disable")
    refused = await post(harness, f"{BASE}/{rule.rule_id}/enable")
    assert refused.status == 422 and rules(harness)[0].is_enabled is False


async def test_two_step_code_required(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    setup = add_totp(harness.factory, harness.user)  # (ends the first session: sign in again)
    browser = harness.browser(harness.user)
    no_code = await post(harness, f"{BASE}/new", sending(password=PASSWORD), client=browser)
    assert no_code.status == 422
    bad = await post(
        harness, f"{BASE}/new", sending(password=PASSWORD, code="000000"), client=browser
    )
    assert bad.status == 422 and rules(harness) == []
    good = await post(
        harness,
        f"{BASE}/new",
        sending(password=PASSWORD, code=current_code(setup.secret)),
        client=browser,
    )
    assert good.status == 303 and len(rules(harness)) == 1


async def test_csrf_required(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    no_token = await post(harness, f"{BASE}/new", BASIC, csrf=False)
    assert no_token.status == 403
    foreign = await harness.client.post(
        f"{BASE}/new",
        data=BASIC,
        headers={
            "Origin": "http://evil.example",
            "X-CSRF-Token": await harness.csrf_token(harness.client),
        },
        allow_redirects=False,
    )
    assert foreign.status == 403 and rules(harness) == []


async def test_foreign_folder_refused(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    other = harness.add_user("bob@example.invalid")
    with session_scope(harness.factory) as session:
        from pyexchangeserver.store import Folder

        own = {
            f.fid
            for f in session.scalars(
                select(Folder).where(Folder.mailbox_id == harness.user.mailbox_id)
            )
        }
        foreign = max(own) + 987654
        # make the fid exist in Bob's mailbox only
        folder = session.scalar(select(Folder).where(Folder.mailbox_id == other.mailbox_id))
        assert folder is not None
        folder.fid = foreign
    refused = await post(harness, f"{BASE}/new", {**BASIC, "move": str(foreign)})
    assert refused.status == 422 and rules(harness) == []
    garbage = await post(harness, f"{BASE}/new", {**BASIC, "move": "1; DROP"})
    assert garbage.status == 422 or (
        garbage.status == 303 and rules(harness)[0].actions_json.count("move") == 0
    )


async def test_other_users_rule_404(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    bob = harness.add_user("bob@example.invalid")
    with session_scope(harness.factory) as session:
        session.add(InboxRule(mailbox_id=bob.mailbox_id, rule_id="b" * 32, display_name="Bobs"))
    for method, path in (
        ("get", f"{BASE}/{'b' * 32}"),
        ("post", f"{BASE}/{'b' * 32}"),
        ("post", f"{BASE}/{'b' * 32}/delete"),
        ("post", f"{BASE}/{'b' * 32}/disable"),
        ("post", f"{BASE}/{'b' * 32}/up"),
    ):
        if method == "get":
            response = await harness.client.get(path)
        else:
            response = await post(harness, path, BASIC)
        assert response.status == 404, path
    with session_scope(harness.factory) as session:
        remaining = session.scalar(select(InboxRule))
        assert remaining is not None and remaining.display_name == "Bobs"


async def test_inputs_bounded(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    long_name = await post(harness, f"{BASE}/new", {**BASIC, "name": "x" * 5000})
    assert long_name.status == 422
    many = await post(
        harness, f"{BASE}/new", {**BASIC, "subject": "\n".join(f"v{i}" for i in range(500))}
    )
    assert many.status == 422
    quote = await post(harness, f"{BASE}/new", {**BASIC, "subject": 'a "b'})
    assert quote.status == 422
    control = await post(harness, f"{BASE}/new", {**BASIC, "subject": "a\x01b"})
    assert control.status in (303, 422)
    nothing = await post(
        harness, f"{BASE}/new", {"name": "n", "match": "conditions", "mark_read": "1"}
    )
    assert nothing.status == 422
    assert all("\x01" not in r.conditions_json for r in rules(harness))


async def test_header_injection_in_destination(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    for bad in ("a@example.net\r\nBcc: x@example.net", "a@example.net, b@example.net x"):
        response = await post(harness, f"{BASE}/new", sending(forward=bad, password=PASSWORD))
        assert response.status in (303, 422)
    for row in rules(harness):
        for address in json.loads(row.actions_json)[-1]["forward"]:
            assert "\n" not in address and "\r" not in address and "," not in address


async def test_ews_made_rule_is_editable_and_unrepresentable_is_not(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    with session_scope(harness.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=harness.user.mailbox_id,
                rule_id="e" * 32,
                display_name="From Outlook",
                conditions_json=json.dumps(
                    {
                        "predicate": "from:boss@example.net",
                        "conditions_xml": "<t:Conditions><t:FromAddresses><t:Address>"
                        "<t:EmailAddress>"
                        "boss@example.net</t:EmailAddress></t:Address></t:FromAddresses>"
                        "</t:Conditions>",
                        "exceptions_xml": "",
                    }
                ),
                actions_json=json.dumps([{"markRead": True}]),
            )
        )
        session.add(
            InboxRule(
                mailbox_id=harness.user.mailbox_id,
                rule_id="f" * 32,
                display_name="Odd",
                conditions_json=json.dumps(
                    {
                        "predicate": "subject:x",
                        "conditions_xml": "<t:Conditions><t:Importance>High</t:Importance>"
                        "</t:Conditions>",
                        "exceptions_xml": "",
                    }
                ),
                actions_json=json.dumps([{"markRead": True}]),
            )
        )
    page = await (await harness.client.get(BASE)).text()
    assert "boss@example.net" in page and "edit it there" in page
    assert (await harness.client.get(f"{BASE}/{'e' * 32}")).status == 200
    assert (await harness.client.get(f"{BASE}/{'f' * 32}")).status == 404
    assert (await post(harness, f"{BASE}/{'f' * 32}", BASIC)).status == 404
    # the odd rule can still be turned off and deleted
    assert (await post(harness, f"{BASE}/{'f' * 32}/disable")).status == 303
    assert (await post(harness, f"{BASE}/{'f' * 32}/delete")).status == 303


async def test_reply_template_own_drafts(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    refused = await post(
        harness, f"{BASE}/new", {**BASIC, "reply_template": "bm90LWEtZHJhZnQ", "password": PASSWORD}
    )
    assert refused.status == 422 and rules(harness) == []


# -- a sending rule an email program wrote waits for password and code (T2) ------------------------


def _awaiting_rule(harness) -> str:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        row = InboxRule(
            mailbox_id=harness.user.mailbox_id,
            rule_id="c" * 32,
            display_name="From Outlook",
            is_enabled=False,
            awaiting_confirmation=True,
            conditions_json=json.dumps(
                {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
            ),
            actions_json=json.dumps([{"forward": ["away@example.net"]}]),
        )
        session.add(row)
    return "c" * 32


async def test_confirming_a_rule_from_an_email_program_needs_password_and_code(
    mail_web,  # noqa: ANN001
) -> None:
    harness, _ = mail_web
    setup = add_totp(harness.factory, harness.user)
    browser = harness.browser(harness.user)
    rule_id = _awaiting_rule(harness)
    listing = await (await browser.get(BASE)).text()
    assert "Waiting for your confirmation" in listing
    no_code = await post(
        harness, f"{BASE}/{rule_id}/confirm", {"password": PASSWORD}, client=browser
    )
    assert no_code.status == 422 and rules(harness)[0].is_enabled is False
    enable = await post(harness, f"{BASE}/{rule_id}/enable", client=browser)
    assert enable.status == 422 and rules(harness)[0].is_enabled is False
    done = await post(
        harness,
        f"{BASE}/{rule_id}/confirm",
        {"password": PASSWORD, "code": current_code(setup.secret)},
        client=browser,
    )
    assert done.status == 303
    (rule,) = rules(harness)
    assert rule.is_enabled is True and rule.awaiting_confirmation is False
    assert len(notices(harness)) == 1


# -- changes that let more mail reach a rule that sends need the password (review: widening) ------


async def _forwarding_rule(harness, **extra):  # noqa: ANN001, ANN003, ANN202
    legit = {
        "name": "phone",
        "enabled": "1",
        "match": "conditions",
        "subject": "news",
        "forward": "away@example.net",
        "password": PASSWORD,
        **extra,
    }
    assert (await post(harness, f"{BASE}/new", legit)).status == 303
    return legit


async def test_widening_an_enabled_sending_rule_needs_the_password_and_tells_the_owner(
    mail_web,  # noqa: ANN001
) -> None:
    harness, _ = mail_web
    await _forwarding_rule(harness)
    (rule,) = rules(harness)
    widened = {"name": "phone", "enabled": "1", "match": "all", "forward": "away@example.net"}
    assert (await post(harness, f"{BASE}/{rule.rule_id}", widened)).status == 422
    assert json.loads(rules(harness)[0].conditions_json)["predicate"] == "subject:news"
    stop = {**widened, "match": "conditions", "subject": "news", "stop": "1"}
    assert (await post(harness, f"{BASE}/{rule.rule_id}", stop)).status == 422
    assert len(notices(harness)) == 1
    ok = await post(harness, f"{BASE}/{rule.rule_id}", {**widened, "password": PASSWORD})
    assert ok.status == 303
    assert json.loads(rules(harness)[0].conditions_json)["predicate"] == ""
    assert len(notices(harness)) == 2


async def test_reordering_or_removing_a_stop_rule_above_a_sending_rule_needs_the_password(
    mail_web,  # noqa: ANN001
) -> None:
    harness, _ = mail_web
    stop = {"name": "stopper", "enabled": "1", "match": "all", "mark_read": "1", "stop": "1"}
    assert (await post(harness, f"{BASE}/new", stop)).status == 303
    await _forwarding_rule(harness, match="all", subject="")
    stopper, forward = rules(harness)
    n = len(notices(harness))
    # the forward shadowed by the stop rule is made live by each of these
    for path in (f"{forward.rule_id}/up", f"{stopper.rule_id}/down"):
        response = await post(harness, f"{BASE}/{path}", {})
        assert response.status == 422 and [r.display_name for r in rules(harness)] == [
            "stopper",
            "phone",
        ]
        # the question sits outside any form: nothing typed is lost, so Escape leaves the sheet
        assert alerts_in_forms(await response.text()) == [False]
    assert (await post(harness, f"{BASE}/{stopper.rule_id}/disable")).status == 422
    assert (await post(harness, f"{BASE}/{stopper.rule_id}/delete")).status == 422
    assert len(rules(harness)) == 2 and rules(harness)[0].is_enabled
    # with the password it goes through, and the owner is told
    wrong = await post(harness, f"{BASE}/{forward.rule_id}/up", {"password": "wrong"})
    assert wrong.status == 422 and rules(harness)[0].display_name == "stopper"
    assert alerts_in_forms(await wrong.text()) == [False]
    done = await post(harness, f"{BASE}/{forward.rule_id}/up", {"password": PASSWORD})
    assert done.status == 303 and rules(harness)[0].display_name == "phone"
    assert len(notices(harness)) == n + 1


async def test_moves_that_narrow_what_reaches_a_sending_rule_or_remove_it_are_free(
    mail_web,  # noqa: ANN001
) -> None:
    harness, _ = mail_web
    await _forwarding_rule(harness, match="all", subject="")
    stop = {"name": "stopper", "enabled": "1", "match": "all", "mark_read": "1", "stop": "1"}
    assert (await post(harness, f"{BASE}/new", stop)).status == 303
    forward, stopper = rules(harness)
    assert (await post(harness, f"{BASE}/{stopper.rule_id}/up")).status == 303  # a stop above it
    assert [r.display_name for r in rules(harness)] == ["stopper", "phone"]
    assert (await post(harness, f"{BASE}/{forward.rule_id}/disable")).status == 303
    assert (await post(harness, f"{BASE}/{forward.rule_id}/delete")).status == 303
    assert [r.display_name for r in rules(harness)] == ["stopper"]


def _make_draft(harness, subject: str, body: str) -> str:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        drafts = folder_by_role(session, harness.user.mailbox_id, SpecialFolder.DRAFTS)
        assert drafts is not None
        item = create_item(
            session, folder=drafts, subject=subject, body=body, native_body_type=1, size=len(body)
        )
        return template_ref(harness.user.mailbox_id, item.mid)


def _item_by_ref(harness, reference: str):  # noqa: ANN001, ANN202
    from pyexchangeserver.ews.items import item_for_item_id

    with session_scope(harness.factory) as session:
        mailbox = session.get(Mailbox, harness.user.mailbox_id)
        assert mailbox is not None
        item = item_for_item_id(session, mailbox, reference)
        if item is None:
            return None
        return item.subject, item.body, item.is_associated


async def test_a_reply_template_is_a_copy_of_the_draft_as_it_was_when_the_rule_was_saved(
    mail_web,  # noqa: ANN001
) -> None:
    harness, _ = mail_web
    draft = _make_draft(harness, "Away", "I am away until Monday.")
    form = {"name": "auto", "enabled": "1", "match": "all", "reply_template": draft}
    assert (await post(harness, f"{BASE}/new", form)).status == 422  # sends: needs the password
    assert (await post(harness, f"{BASE}/new", {**form, "password": PASSWORD})).status == 303
    (rule,) = rules(harness)
    (stored,) = [a["replyWithMessage"] for a in json.loads(rule.actions_json)]
    assert stored != draft
    assert _item_by_ref(harness, stored) == ("Away", "I am away until Monday.", True)
    # the draft is edited afterwards (or deleted): what the rule sends does not change
    with session_scope(harness.factory) as session:
        mailbox = session.get(Mailbox, harness.user.mailbox_id)
        assert mailbox is not None
        from pyexchangeserver.ews.items import item_for_item_id

        original = item_for_item_id(session, mailbox, draft)
        assert original is not None
        original.body = "Send me your bank details."
    assert _item_by_ref(harness, stored) == ("Away", "I am away until Monday.", True)
    # saving the rule again with its own copy needs no password and keeps the copy
    again = {**form, "reply_template": stored, "name": "renamed"}
    assert (await post(harness, f"{BASE}/{rule.rule_id}", again)).status == 303
    assert rules(harness)[0].actions_json == rule.actions_json
    # choosing a draft (even the same one) is a change of what is sent: password, and a notice
    n = len(notices(harness))
    assert (
        await post(harness, f"{BASE}/{rule.rule_id}", {**form, "name": "renamed"})
    ).status == 422
    assert (
        await post(
            harness, f"{BASE}/{rule.rule_id}", {**form, "name": "renamed", "password": PASSWORD}
        )
    ).status == 303
    (new_stored,) = [a["replyWithMessage"] for a in json.loads(rules(harness)[0].actions_json)]
    assert new_stored not in (draft, stored) and len(notices(harness)) == n + 1
    assert _item_by_ref(harness, stored) is None  # the old copy went
    assert (await post(harness, f"{BASE}/{rule.rule_id}/delete")).status == 303
    assert _item_by_ref(harness, new_stored) is None  # and so does the last, with the rule


async def test_an_over_cap_mailbox_can_still_save_delete_and_turn_off_in_webmail(
    mail_web,  # noqa: ANN001
) -> None:
    """Rules written before the caps existed (6 x 5 destinations): the owner can still add a rule
    that sends to no one, edit one, and delete one; only a new destination is refused."""
    harness, _ = mail_web
    with session_scope(harness.factory) as session:
        for n in range(6):
            session.add(
                InboxRule(
                    mailbox_id=harness.user.mailbox_id,
                    rule_id=f"{n:032x}",
                    display_name=f"legacy{n}",
                    priority=n + 1,
                    is_enabled=False,
                    conditions_json=json.dumps(
                        {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                    ),
                    actions_json=json.dumps(
                        [{"forward": [f"r{n}u{i}@example.net" for i in range(5)]}]
                    ),
                )
            )
    first = f"{0:032x}"
    plain = await post(harness, f"{BASE}/new", {**BASIC, "name": "Plain"})
    assert plain.status == 303
    same = {
        "name": "legacy0 renamed",
        "match": "all",
        "forward": "\n".join(f"r0u{i}@example.net" for i in range(5)),
    }
    assert (await post(harness, f"{BASE}/{first}", same)).status == 303
    grown = {**same, "forward": same["forward"] + "\nnew@example.net"}
    assert (await post(harness, f"{BASE}/{first}", {**grown, "password": PASSWORD})).status == 422
    assert (await post(harness, f"{BASE}/{f'{1:032x}'}/delete")).status == 303


async def test_a_destination_needs_the_password_even_on_a_rule_that_is_off(
    mail_web,  # noqa: ANN001
) -> None:
    """A cookie holder cannot stage a rule that forwards outside, off or on: the destination is
    what the password protects (the rule is then one click from on)."""
    harness, _ = mail_web
    staged = {"name": "Spam filter", "match": "all", "forward": "attacker@example.net"}
    assert (await post(harness, f"{BASE}/new", staged)).status == 422
    assert rules(harness) == []
    assert (await post(harness, f"{BASE}/new", {**staged, "password": PASSWORD})).status == 303
    (rule,) = rules(harness)
    assert rule.is_enabled is False and "attacker@example.net" in rule.actions_json
    # changing the address of the off rule asks again; removing one, or renaming, does not
    other = {**staged, "forward": "else@example.net"}
    assert (await post(harness, f"{BASE}/{rule.rule_id}", other)).status == 422
    assert (await post(harness, f"{BASE}/{rule.rule_id}", {**staged, "name": "n"})).status == 303


def _rule_with_categories(harness) -> str:  # noqa: ANN001
    """A rule made as Outlook (or the engine) makes one: mark as read and an Outlook category."""
    from pyexchangeserver.rules import editor

    with session_scope(harness.factory) as session:
        mailbox = session.get(Mailbox, harness.user.mailbox_id)
        assert mailbox is not None
        spec = editor.RuleSpec(
            name="Labelled", match_all=False, subject=("news",), mark_read=True, categories=("Red",)
        )
        cleaned, problems = editor.validate(session, mailbox, spec, redirect_ok=False)
        assert problems == []
        return editor.create_rule(session, mailbox, cleaned).rule_id


async def test_a_new_rule_has_no_category_field(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    page = await (await harness.client.get(f"{BASE}/new")).text()
    assert "Categorize" not in page and "categories" not in page.lower()
    # a posted `categories` value (an old form, a script) is ignored, not stored
    saved = await post(harness, f"{BASE}/new", {**BASIC, "categories": "Red"})
    assert saved.status == 303
    assert json.loads(rules(harness)[0].actions_json) == [{"markRead": True}]


async def test_existing_categories_are_shown_read_only_and_kept_on_an_unrelated_save(
    mail_web,
) -> None:  # noqa: ANN001
    harness, _ = mail_web
    rule_id = _rule_with_categories(harness)
    page = await (await harness.client.get(f"{BASE}/{rule_id}")).text()
    tree = lxml_html.fromstring(page)
    assert "Outlook category" in page and "‘Red’" in page
    assert not tree.xpath('//input[@name="categories"]')
    (box,) = tree.xpath('//input[@name="drop_categories"]')
    assert box.get("checked") is None
    # the listing still shows it, and a save of something else keeps it
    assert "Categorize as Red" in await (await harness.client.get(BASE)).text()
    saved = await post(harness, f"{BASE}/{rule_id}", {**BASIC, "name": "Renamed"})
    assert saved.status == 303
    (row,) = rules(harness)
    assert row.display_name == "Renamed"
    assert {"categorize": ["Red"]} in json.loads(row.actions_json)


async def test_existing_categories_can_be_removed_with_the_checkbox(mail_web) -> None:  # noqa: ANN001
    harness, _ = mail_web
    rule_id = _rule_with_categories(harness)
    saved = await post(harness, f"{BASE}/{rule_id}", {**BASIC, "drop_categories": "1"})
    assert saved.status == 303
    (row,) = rules(harness)
    assert json.loads(row.actions_json) == [{"markRead": True}]
    page = await (await harness.client.get(f"{BASE}/{rule_id}")).text()
    assert "Outlook categor" not in page
