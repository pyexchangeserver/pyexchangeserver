"""The webmail rules editor's model over the rows EWS also manages (docs/rules-editor.md).

* a rule made through the editor reads back through GetInboxRules as a client would have written
  it (same predicate, same ``t:Conditions``), and a rule made through UpdateInboxRules is read by
  the editor (round trip both ways);
* a rule the editor cannot reproduce exactly is not editable (T14);
* the notice mail of a change that adds or enables a sending action, on both paths (T3, T4), to
  the owner and to the admins;
* the EWS write path applies the shared destination safeguards (T5, T8, T9).
"""

from __future__ import annotations

import email
import email.policy
import json
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import notices, pushhook
from pyexchangeserver.config import Config
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.rules import changes, editor
from pyexchangeserver.rules.editor import RuleSpec
from pyexchangeserver.store import (
    InboxRule,
    Item,
    Mailbox,
    SpecialFolder,
    app_passwords,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.models import MailDomain, WebTotp
from pyexchangeserver.store.service import folder_by_role

ALICE = "alice@example.com"


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rules.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice")
        create_user(session, "bob@example.com", "pw", display_name="Bob")
    return factory


@pytest_asyncio.fixture
async def ews(factory: sessionmaker[Session]) -> AsyncIterator[TestClient]:
    config = Config(srs_secret="s", srs_domain="example.com")
    client = TestClient(TestServer(build_ews_app(factory, config=config)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


def _m(name: str) -> str:
    return f"{{{NS_M}}}{name}"


def _t(name: str) -> str:
    return f"{{{NS_T}}}{name}"


def _mailbox(session: Session, address: str = ALICE) -> Mailbox:
    return session.execute(
        select(Mailbox).where(Mailbox.owner.has(primary_address=address))
    ).scalar_one()


def _client(ews: TestClient, password: str = "pw") -> EwsClient:
    return EwsClient(ews, username=ALICE, password=password)


def _update(*ops: str) -> str:
    return f"<m:UpdateInboxRules><m:Operations>{''.join(ops)}</m:Operations></m:UpdateInboxRules>"


def _create(rule: str) -> str:
    return f"<t:CreateRuleOperation><t:Rule>{rule}</t:Rule></t:CreateRuleOperation>"


def _addresses(*addrs: str) -> str:
    return "".join(
        f"<t:Address><t:EmailAddress>{escape(a)}</t:EmailAddress></t:Address>" for a in addrs
    )


def _forward_rule(*addrs: str, name: str = "fwd") -> str:
    return (
        f"<t:DisplayName>{name}</t:DisplayName><t:Priority>1</t:Priority>"
        "<t:IsEnabled>true</t:IsEnabled>"
        "<t:Conditions><t:ContainsSubjectStrings><t:String>x</t:String>"
        "</t:ContainsSubjectStrings></t:Conditions>"
        f"<t:Actions><t:ForwardToRecipients>{_addresses(*addrs)}</t:ForwardToRecipients>"
        "</t:Actions>"
    )


def _inbox_notices(factory: sessionmaker[Session], address: str = ALICE) -> list[Item]:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        items = list(session.scalars(select(Item).where(Item.folder_id == inbox.id)))
        for item in items:
            _ = item.subject, item.mime_blob
            session.expunge(item)
        return items


# ------------------------------------------------------------------ the editor and EWS agree


async def test_editor_rule_reads_back_through_getinboxrules(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        spec = RuleSpec(
            name="News",
            subject=("weekly news", "digest"),
            from_=("list@example.net",),
            mark_read=True,
            categories=("Red",),
            stop=True,
        )
        cleaned, problems = editor.validate(session, mailbox, spec, redirect_ok=True)
        assert problems == []
        editor.create_rule(session, mailbox, cleaned)
    response = await _client(ews).call("<m:GetInboxRules/>")
    inbox_rules = response.find(_m("InboxRules"))
    assert inbox_rules is not None
    (rule,) = inbox_rules.findall(_t("Rule"))
    conditions = rule.find(_t("Conditions"))
    assert conditions is not None
    assert [c.tag for c in conditions] == [_t("ContainsSubjectStrings"), _t("FromAddresses")]
    subjects = conditions.find(_t("ContainsSubjectStrings"))
    assert subjects is not None
    assert [s.text for s in subjects] == ["weekly news", "digest"]
    actions = rule.find(_t("Actions"))
    assert actions is not None
    assert [a.tag for a in actions] == [
        _t("AssignCategories"),
        _t("MarkAsRead"),
        _t("StopProcessingRules"),
    ]
    with session_scope(factory) as session:
        (row,) = session.scalars(select(InboxRule))
        assert json.loads(row.conditions_json)["predicate"] == (
            '(subject:"weekly news" OR subject:digest) from:list@example.net'
        )
        assert row.is_stop is True


async def test_editor_lowering_is_byte_identical_to_the_ews_write(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """The same rule written through UpdateInboxRules and through the editor stores the same
    conditions and actions."""
    body = (
        "<t:DisplayName>a</t:DisplayName><t:Priority>1</t:Priority><t:IsEnabled>true</t:IsEnabled>"
        "<t:Conditions><t:ContainsSubjectStrings><t:String>one</t:String><t:String>two</t:String>"
        "</t:ContainsSubjectStrings><t:SentToAddresses>"
        f"{_addresses('me@example.net')}</t:SentToAddresses></t:Conditions>"
        "<t:Actions><t:MarkAsRead>true</t:MarkAsRead></t:Actions>"
    )
    response = await _client(ews).call(_update(_create(body)))
    assert response.get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        (via_ews,) = session.scalars(select(InboxRule))
        mailbox = _mailbox(session)
        spec = editor.spec_of(via_ews)  # EWS-made rule is editable in the editor
        assert spec is not None
        assert spec.subject == ("one", "two") and spec.sent_to == ("me@example.net",)
        other = editor.create_rule(session, mailbox, spec)
        assert other.conditions_json == via_ews.conditions_json
        assert other.actions_json == via_ews.actions_json


def test_unrepresentable_rule_not_editable(factory: sessionmaker[Session]) -> None:
    """Exceptions, an unknown condition, a duplicate action: listed, never rewritten (T14)."""
    shapes = [
        {
            "predicate": "subject:x",
            "conditions_xml": "<t:Conditions><t:ContainsSubjectStrings><t:String>x</t:String>"
            "</t:ContainsSubjectStrings></t:Conditions>",
            "exceptions_xml": "<t:Exceptions><t:HasAttachments>true</t:HasAttachments>"
            "</t:Exceptions>",
        },
        {
            "predicate": "subject:x",
            "conditions_xml": "<t:Conditions><t:ContainsSubjectStrings><t:String>x</t:String>"
            "</t:ContainsSubjectStrings><t:HasAttachments>true</t:HasAttachments></t:Conditions>",
            "exceptions_xml": "",
        },
        {"predicate": "", "conditions_xml": "", "exceptions_xml": ""},
    ]
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        rows = []
        for index, envelope in enumerate(shapes):
            actions = [{"markRead": True}]
            if index == 2:
                actions = [{"markRead": True}, {"markRead": True}, {"flarp": 1}]
            row = InboxRule(
                mailbox_id=mailbox.id,
                rule_id=f"{index}" * 32,
                conditions_json=json.dumps(envelope),
                actions_json=json.dumps(actions),
            )
            session.add(row)
            rows.append(row)
        session.flush()
        assert [editor.spec_of(row) for row in rows] == [None, None, None]


def test_condition_values_cannot_widen_a_rule(factory: sessionmaker[Session]) -> None:
    """A value that would lower to nothing (only quotes) is refused, never stored as match-all."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        for bad in ('"', "“", "a\x00b", "x" * 201):
            _, problems = editor.validate(
                session,
                mailbox,
                RuleSpec(name="r", subject=(bad,), mark_read=True),
                redirect_ok=True,
            )
            assert problems, bad
        _, problems = editor.validate(
            session, mailbox, RuleSpec(name="r", mark_read=True), redirect_ok=True
        )
        assert problems  # no condition and not "all messages"
        _, problems = editor.validate(
            session, mailbox, RuleSpec(name="r", match_all=True, mark_read=True), redirect_ok=True
        )
        assert problems == []


def test_foreign_folder_refused(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        bob = _mailbox(session, "bob@example.com")
        bob_inbox = folder_by_role(session, bob.id, SpecialFolder.INBOX)
        own_inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert bob_inbox and own_inbox
        # fids are per mailbox: pick a fid that exists only in Bob's mailbox
        own = {fid for fid, _ in editor.own_mail_folders(session, mailbox)}
        foreign = next(
            (f.fid for f in bob.folders if f.fid not in own),
            max(own) + 12345,
        )
        _, problems = editor.validate(
            session,
            mailbox,
            RuleSpec(name="r", match_all=True, move_fid=foreign),
            redirect_ok=True,
        )
        assert any("not one of your folders" in p for p in problems)
        _, problems = editor.validate(
            session,
            mailbox,
            RuleSpec(name="r", match_all=True, move_fid=own_inbox.fid),
            redirect_ok=True,
        )
        assert problems == []


# ------------------------------------------------------------------ notices


async def test_ews_forward_rule_sends_a_notice_with_source_and_undo(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    response = await _client(ews).call(_update(_create(_forward_rule("away@example.net"))))
    assert response.get("ResponseClass") == "Success"
    (notice,) = _inbox_notices(factory)
    assert notice.mime_blob is not None
    text = notice.mime_blob.decode()
    assert "away@example.net" in text and "EWS" in text
    assert "undo" in text.lower() and "Settings, Rules" in text
    assert "X-Pyexchange-Notice: sending-rule" in text


async def test_ews_rule_without_sending_action_sends_no_notice(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    rule = (
        "<t:DisplayName>q</t:DisplayName><t:Priority>1</t:Priority><t:IsEnabled>true</t:IsEnabled>"
        "<t:Actions><t:MarkAsRead>true</t:MarkAsRead></t:Actions>"
    )
    await _client(ews).call(_update(_create(rule)))
    assert _inbox_notices(factory) == []


async def test_notice_not_repeated_for_unrelated_edit_but_sent_on_enable(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    client = _client(ews)
    await client.call(_update(_create(_forward_rule("away@example.net"))))
    with session_scope(factory) as session:
        (row,) = session.scalars(select(InboxRule))
        rule_id = row.rule_id

    def set_op(extra: str) -> str:
        return (
            f"<t:SetRuleOperation><t:Rule><t:RuleId>{rule_id}</t:RuleId>{extra}"
            "</t:Rule></t:SetRuleOperation>"
        )

    await client.call(_update(set_op("<t:DisplayName>renamed</t:DisplayName>")))
    assert len(_inbox_notices(factory)) == 1  # a rename of a sending rule is not new sending
    await client.call(_update(set_op("<t:IsEnabled>false</t:IsEnabled>")))
    assert len(_inbox_notices(factory)) == 1  # turning off tells nothing
    await client.call(_update(set_op("<t:IsEnabled>true</t:IsEnabled>")))
    assert len(_inbox_notices(factory)) == 2  # turning on does


def _text(notice: Item) -> str:
    message = email.message_from_bytes(notice.mime_blob or b"", policy=email.policy.default)
    assert isinstance(message, EmailMessage)
    return message.get_content()


def _make_admins(factory: sessionmaker[Session], *addresses: str) -> None:
    with session_scope(factory) as session:
        for address in addresses:
            _mailbox(session, address).owner.is_admin = True


@pytest.fixture
def pushed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the phone is told, in order."""
    sentences: list[str] = []
    monkeypatch.setattr(
        notices, "NTFY_HOOK", lambda notice: sentences.append(pushhook.sentence_for(notice)[0])
    )
    return sentences


async def test_the_admins_are_told_of_a_new_sending_rule_too_and_the_phone_once(
    factory: sessionmaker[Session], ews: TestClient, pushed: list[str]
) -> None:
    """Whoever took the account over can delete the owner's notice. The admins' says what Admin >
    Forwarding shows: the account, the rule and where it sends to."""
    with session_scope(factory) as session:
        create_user(session, "carol@example.com", "pw").is_admin = True
    _make_admins(factory, "bob@example.com")
    await _client(ews).call(_update(_create(_forward_rule("away@example.net", name="All out"))))
    assert len(_inbox_notices(factory)) == 1
    for admin in ("bob@example.com", "carol@example.com"):
        (notice,) = _inbox_notices(factory, admin)
        assert notice.subject == f"Sending rule added or turned on: {ALICE}"
        assert b"X-Pyexchange-Notice: sending-rule" in (notice.mime_blob or b"")
        text = _text(notice)
        assert f"a rule on {ALICE} that sends mail was added" in text and "(EWS)" in text
        assert "All out: forwards a copy to away@example.net" in text
        assert "Admin > Forwarding" in text and "your mail program" not in text
    assert pushed == [
        "A rule that sends mail was added or turned on; see Admin > Forwarding."
    ]  # one event, however many Inboxes
    # what is not told to the owner is not told to the admins
    rule_id = _only_rule(factory).rule_id
    await _client(ews).call(_update(_set_rule(rule_id, "<t:IsEnabled>false</t:IsEnabled>")))
    assert len(_inbox_notices(factory, "bob@example.com")) == len(pushed) == 1


async def test_a_sending_rule_that_waits_for_its_owner_is_told_to_the_admins_as_that(
    factory: sessionmaker[Session], ews: TestClient, pushed: list[str]
) -> None:
    _make_admins(factory, "bob@example.com")
    client = _client(ews, _two_step(factory))
    await client.call(_update(_create(_forward_rule("away@example.net"))))
    (notice,) = _inbox_notices(factory, "bob@example.com")
    assert notice.subject == f"Sending rule waiting for its owner: {ALICE}"
    text = _text(notice)
    assert "stored OFF until the owner confirms it" in text and "away@example.net" in text
    assert pushed == [
        "A rule that sends mail is awaiting its owner's confirmation; see Admin > Forwarding."
    ]


async def test_an_admin_is_told_once_of_a_rule_of_their_own(
    factory: sessionmaker[Session], ews: TestClient, pushed: list[str]
) -> None:
    _make_admins(factory, ALICE)
    await _client(ews).call(_update(_create(_forward_rule("away@example.net"))))
    (notice,) = _inbox_notices(factory)
    assert notice.subject == "A rule that sends your mail on was added or turned on"
    assert len(pushed) == 1 and _inbox_notices(factory, "bob@example.com") == []


def test_notice_is_not_forwarded(factory: sessionmaker[Session]) -> None:
    """The notice is delivered with hooks off: a match-all forward rule does not carry it out."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        session.add(
            InboxRule(
                mailbox_id=mailbox.id,
                rule_id="f" * 32,
                display_name="all",
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{"forward": ["out@example.net"]}, {"markRead": True}]),
            )
        )
        session.flush()
        before = changes.snapshot(session, mailbox)
        before = {}
        assert changes.notify(session, mailbox, before, source="webmail", client="192.0.2.1") == 1
        session.flush()
        from pyexchangeserver.store.models import OutboundMessage

        assert session.scalars(select(OutboundMessage)).all() == []
    (notice,) = _inbox_notices(factory)
    assert notice.is_read is False  # the rule's mark-read did not run on it


# ------------------------------------------------------------------ EWS shares the safeguards


@pytest.mark.parametrize(
    "bad",
    [
        "a@example.net, b@example.net",
        "a@example.net\r\nBcc: x@example.net",
        "Name <a@example.net>",
        "not-an-address",
        "a b@example.net",
        "alice@example.com",  # the mailbox's own address
        "a@[192.0.2.1]",
    ],
)
async def test_ews_refuses_bad_destinations(ews: TestClient, factory, bad: str) -> None:  # noqa: ANN001
    response = await _client(ews).call(_update(_create(_forward_rule(bad))))
    assert response.get("ResponseClass") == "Error"
    with session_scope(factory) as session:
        assert session.scalars(select(InboxRule)).all() == []


async def test_ews_destination_caps(ews: TestClient, factory) -> None:  # noqa: ANN001
    six = [f"u{i}@example.net" for i in range(6)]
    response = await _client(ews).call(_update(_create(_forward_rule(*six))))
    assert response.get("ResponseClass") == "Error"
    # 4 rules x 5 = 20 passes, the 5th rule's destinations push the mailbox over 20
    client = _client(ews)
    for n in range(4):
        five = [f"r{n}u{i}@example.net" for i in range(5)]
        ok = await client.call(_update(_create(_forward_rule(*five, name=f"r{n}"))))
        assert ok.get("ResponseClass") == "Success"
    over = await client.call(_update(_create(_forward_rule("one@example.net", name="r5"))))
    assert over.get("ResponseClass") == "Error"


async def test_ews_outside_forwarding_switch(ews: TestClient, factory) -> None:  # noqa: ANN001
    with session_scope(factory) as session:
        session.add(MailDomain(name="example.com", allow_outside_forwarding=False))
    client = _client(ews)
    refused = await client.call(_update(_create(_forward_rule("away@example.net"))))
    assert refused.get("ResponseClass") == "Error"
    ok = await client.call(_update(_create(_forward_rule("bob@example.com"))))
    assert ok.get("ResponseClass") == "Success"


# -- layering: the web reaches the editor, so the editor and the lowering import no ews -----------


def _imports_of(path: Path) -> set[str]:
    import ast

    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            found.add(("." * node.level) + (node.module or ""))
    return found


@pytest.mark.parametrize("name", ["lowering", "editor", "changes", "safeguards"])
def test_the_modules_the_web_uses_import_no_ews(name: str) -> None:
    import pyexchangeserver.rules as rules_package

    path = Path(rules_package.__file__).with_name(f"{name}.py")
    assert not [m for m in _imports_of(path) if m.startswith("..ews") or ".ews" in m]


def test_the_lowering_namespaces_are_the_wire_ones() -> None:
    from pyexchangeserver.rules import lowering

    assert (lowering.NS_T, lowering.NS_M) == (NS_T, NS_M)


# ------------------------------------------------------------------ two-step and EWS (T2)


def _two_step(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        user = _mailbox(session).owner
        session.add(WebTotp(user_id=user.id, secret="JBSWY3DPEHPK3PXP"))
        session.flush()
        return app_passwords.issue(session, user, "Mail")


def _only_rule(factory: sessionmaker[Session]) -> InboxRule:
    with session_scope(factory) as session:
        (row,) = session.scalars(select(InboxRule))
        session.expunge(row)
        return row


def _set_rule(rule_id: str, extra: str) -> str:
    return (
        f"<t:SetRuleOperation><t:Rule><t:RuleId>{rule_id}</t:RuleId>{extra}"
        "</t:Rule></t:SetRuleOperation>"
    )


async def test_ews_sending_rule_of_a_two_step_account_is_stored_off_until_confirmed(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """EWS takes an app password, so a stolen device credential must not switch on a forward for an
    account whose webmail wants a code too: Success (Outlook must not break), but stored off,
    shown off by GetInboxRules, and the notice says where to confirm it."""
    client = _client(ews, _two_step(factory))
    response = await client.call(_update(_create(_forward_rule("away@example.net"))))
    assert response.get("ResponseClass") == "Success"
    row = _only_rule(factory)
    assert row.is_enabled is False and row.awaiting_confirmation is True
    listed = await client.call("<m:GetInboxRules/>")
    inbox_rules = listed.find(_m("InboxRules"))
    assert inbox_rules is not None
    (rule,) = inbox_rules.findall(_t("Rule"))
    assert rule.findtext(_t("IsEnabled")) == "false"
    (notice,) = _inbox_notices(factory)
    assert notice.mime_blob is not None
    text = notice.mime_blob.decode()
    assert "waiting for your confirmation" in text and "Settings, Rules" in text
    assert "away@example.net" in text


async def test_ews_change_and_enable_of_a_sending_rule_are_held_too(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    client = _client(ews)
    await client.call(_update(_create(_forward_rule("away@example.net"))))  # (no two-step yet)
    rule_id = _only_rule(factory).rule_id
    assert _only_rule(factory).is_enabled is True
    client = _client(ews, _two_step(factory))
    # a rename keeps it on: nothing about what is sent changed
    await client.call(_update(_set_rule(rule_id, "<t:DisplayName>renamed</t:DisplayName>")))
    assert _only_rule(factory).is_enabled is True
    # a new destination is held
    other = f"<t:Actions><t:ForwardToRecipients>{_addresses('other@example.net')}"
    other += "</t:ForwardToRecipients></t:Actions>"
    await client.call(_update(_set_rule(rule_id, other)))
    row = _only_rule(factory)
    assert row.is_enabled is False and row.awaiting_confirmation is True
    # sending the same thing again, enabled, does not get it going and does not tell again
    count = len(_inbox_notices(factory))
    await client.call(_update(_set_rule(rule_id, "<t:IsEnabled>true</t:IsEnabled>")))
    row = _only_rule(factory)
    assert row.is_enabled is False and row.awaiting_confirmation is True
    assert len(_inbox_notices(factory)) == count


async def test_ews_rule_that_does_not_send_is_not_held_for_two_step(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    client = _client(ews, _two_step(factory))
    rule = (
        "<t:DisplayName>q</t:DisplayName><t:Priority>1</t:Priority><t:IsEnabled>true</t:IsEnabled>"
        "<t:Actions><t:MarkAsRead>true</t:MarkAsRead></t:Actions>"
    )
    await client.call(_update(_create(rule)))
    assert _only_rule(factory).is_enabled is True


async def test_ews_turning_off_a_stop_rule_above_a_sending_rule_holds_the_sending_rule(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """A stop rule above a forward shields it; turning the stop rule off over EWS lets mail reach
    the forward, so for a two-step account the forward waits for confirmation."""
    client = _client(ews)
    stop = (
        "<t:DisplayName>stop</t:DisplayName><t:Priority>1</t:Priority>"
        "<t:IsEnabled>true</t:IsEnabled><t:Actions><t:StopProcessingRules>true"
        "</t:StopProcessingRules></t:Actions>"
    )
    forward = _forward_rule("away@example.net").replace("<t:Priority>1", "<t:Priority>2")
    await client.call(_update(_create(stop), _create(forward)))
    with session_scope(factory) as session:
        stop_id = session.scalar(select(InboxRule.rule_id).where(InboxRule.display_name == "stop"))
    assert stop_id is not None
    client = _client(ews, _two_step(factory))
    await client.call(_update(_set_rule(stop_id, "<t:IsEnabled>false</t:IsEnabled>")))
    with session_scope(factory) as session:
        row = session.scalar(select(InboxRule).where(InboxRule.display_name == "fwd"))
        assert row is not None
        assert row.is_enabled is False and row.awaiting_confirmation is True


# ------------------------------------------------------------------ rules from before the caps


def _legacy_rows(factory: sessionmaker[Session], count: int) -> list[str]:
    """Rules written before the caps existed: five destinations each, over the 20 in all."""
    ids = []
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        for n in range(count):
            rid = f"{n:032x}"
            ids.append(rid)
            session.add(
                InboxRule(
                    mailbox_id=mailbox.id,
                    rule_id=rid,
                    display_name=f"legacy{n}",
                    priority=n + 1,
                    conditions_json=json.dumps(
                        {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                    ),
                    actions_json=json.dumps(
                        [{"forward": [f"r{n}u{i}@example.net" for i in range(5)]}]
                    ),
                )
            )
    return ids


def _rules_now(factory: sessionmaker[Session]) -> dict[str, bool]:
    with session_scope(factory) as session:
        return {r.rule_id: bool(r.is_enabled) for r in session.scalars(select(InboxRule))}


async def test_an_over_cap_mailbox_can_still_delete_and_turn_off_over_ews(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    ids = _legacy_rows(factory, 6)  # 30 destinations, over the 20 cap
    client = _client(ews)
    disable = await client.call(_update(_set_rule(ids[1], "<t:IsEnabled>false</t:IsEnabled>")))
    assert disable.get("ResponseClass") == "Success"
    delete = await client.call(
        _update(f"<t:DeleteRuleOperation><t:RuleId>{ids[0]}</t:RuleId></t:DeleteRuleOperation>")
    )
    assert delete.get("ResponseClass") == "Success"
    now = _rules_now(factory)
    assert ids[0] not in now and now[ids[1]] is False


async def test_an_unchanged_over_cap_rule_sent_again_is_accepted_but_not_grown(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """Outlook sends a rule again with every field; the caps it already exceeds are not new."""
    ids = _legacy_rows(factory, 6)
    client = _client(ews)

    def actions(*addresses: str) -> str:
        return (
            f"<t:Actions><t:ForwardToRecipients>{_addresses(*addresses)}"
            "</t:ForwardToRecipients></t:Actions>"
        )

    same = [f"r0u{i}@example.net" for i in range(5)]
    again = await client.call(
        _update(_set_rule(ids[0], "<t:DisplayName>renamed</t:DisplayName>" + actions(*same)))
    )
    assert again.get("ResponseClass") == "Success"
    fewer = await client.call(_update(_set_rule(ids[0], actions(*same[:2]))))
    assert fewer.get("ResponseClass") == "Success"
    grown = await client.call(_update(_set_rule(ids[0], actions(*same, "new@example.net"))))
    assert grown.get("ResponseClass") == "Error"  # a sixth address on one rule
    other = await client.call(_update(_set_rule(ids[2], actions("new@example.net"))))
    assert other.get("ResponseClass") == "Error"  # a changed destination in an over-cap mailbox


async def test_under_impersonation_the_notice_names_the_account_that_signed_in(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """An account that may impersonate the mailbox changes its rules: the notice in the owner's
    Inbox says who signed in, not only that "an email program" did."""
    import base64

    from pyexchangeserver.ews.soap import build_request_envelope
    from pyexchangeserver.ews.transport import EWS_PATH
    from pyexchangeserver.store import create_user, set_delegate

    with session_scope(factory) as session:
        assistant = create_user(session, "assistant@example.com", "pw")
        set_delegate(session, _mailbox(session), assistant, can_impersonate=True)
    envelope = build_request_envelope(
        _update(_create(_forward_rule("away@example.net"))), impersonate=ALICE
    )
    token = base64.b64encode(b"assistant@example.com:pw").decode()
    response = await ews.post(
        EWS_PATH,
        data=envelope.encode("utf-8"),
        headers={"Content-Type": "text/xml", "Authorization": f"Basic {token}"},
    )
    assert response.status == 200 and b'ResponseClass="Success"' in await response.read()
    (notice,) = _inbox_notices(factory)
    assert notice.mime_blob is not None
    import email

    body = email.message_from_bytes(notice.mime_blob).get_payload(decode=True)
    assert isinstance(body, bytes)
    assert "by assistant@example.com acting on this mailbox" in body.decode()
