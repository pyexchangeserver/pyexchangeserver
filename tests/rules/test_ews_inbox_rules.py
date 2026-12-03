"""Server-side inbox rules ([MS-OXWSRULES] / [MS-OXORULE]).

The ``InboxRule`` row is the shared substrate of the rules subsystem: the EWS
ops (GetInboxRules/UpdateInboxRules) round-trip it and the delivery-time engine
evaluates it. Item 01 pins the storage contract — the reconciled column set,
the public ``store`` export, and the ``(mailbox_id, rule_id)`` uniqueness that
keeps server-minted RuleIds unambiguous within a mailbox. Item 02 pins the read
path — GetInboxRules echoes the stored rules in ``(priority ASC, id ASC)``
order as a DIRECT ResponseMessageType (no ``m:ResponseMessages`` wrapper), with
the ``t:Conditions``/``t:Exceptions`` sub-XML verbatim from the stored envelope
and ``t:Actions`` rebuilt from the stored action list in client-sent order.
Item 03 pins the write path — the UpdateInboxRules Operations batch is
all-or-nothing (any invalid operation rolls the WHOLE savepoint back, zero rows
persist), Create mints an immutable server-side ``uuid4().hex`` RuleId, the
supported condition predicates lower into one storable AQS query string, and
the action ACCEPT-list turns every forwarding-class action into a typed
validation error -- ``ErrorInboxRulesValidationError`` with ``RuleOperationErrors`` (the ARC/SRS
decline enforced on write, never a silent drop).

The write path admits ``ForwardToRecipients``/``ForwardAsAttachmentToRecipients``
(resend FROM the mailbox owner — SPF/DKIM-aligned, no SRS needed) end to end:
parsed into ``actions_json`` on write, echoed back by Get. (``ServerReplyWithMessage`` is
admitted too, see below.)

``RedirectToRecipients`` is admitted too, but only DYNAMICALLY — gated on
``ctx.config`` carrying both ``srs_secret`` and ``srs_domain`` (SRS), never
via the static accept-list — so the SAME rule round-trips end to end against
the SRS-configured ``ews_srs`` app fixture but stays a typed validation
error against the config-less ``ews`` fixture every other test in this file uses.

``ServerReplyWithMessage`` is admitted too — the last action — and,
unlike ``RedirectToRecipients``, back onto the STATIC accept-list: it composes
a brand-new message FROM the mailbox owner (SPF/DKIM-aligned, no SRS needed,
like forward), not a resend preserving the original sender. It is a
``t:ItemIdType`` — an EMPTY element carrying an ``Id`` attribute naming a
stored reply-TEMPLATE message, not a recipient array or inline body — parsed
into ``{"replyWithMessage": <itemId>}``; a missing/empty ``Id`` is a typed
validation error, the same "could never fire" rejection as an empty
forward recipient list.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import encode_folder_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    InboxRule,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    """One store with two provisioned users (constraint scoping needs both)."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rules.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
        create_user(session, "bob@example.com", "pw", display_name="Bob Example")
    return factory


@pytest_asyncio.fixture
async def ews(factory: sessionmaker[Session]) -> AsyncIterator[TestClient]:
    """The EWS app over the shared store fixture — NO config (SRS off), the
    default of every test but the RedirectToRecipients admission tests."""
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def ews_srs(factory: sessionmaker[Session]) -> AsyncIterator[TestClient]:
    """The SAME EWS app/store, but with a config carrying SRS — the only
    shape that admits RedirectToRecipients (the dynamic accept gate,
    :func:`pyexchangeserver.ews.operations.updateinboxrules._srs_configured`)."""
    config = Config(srs_secret="test-srs-secret", srs_domain="example.com")
    client = TestClient(TestServer(build_ews_app(factory, config=config)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


def _mailbox_id(session: Session, address: str) -> int:
    mailbox = session.execute(
        select(Mailbox).where(Mailbox.owner.has(primary_address=address))
    ).scalar_one()
    return mailbox.id


# --------------------------------------------------------------------------- #
# Item 01 — storage model + store export
# --------------------------------------------------------------------------- #


def test_inbox_rule_model_persists_and_exports(factory: sessionmaker[Session]) -> None:
    """The public ``store`` export persists, round-trips, and enforces uniqueness."""
    rule_id = "a" * 32  # uuid4().hex-shaped opaque token
    conditions = (
        '{"predicate": "subject:news from:list@example.com",'
        ' "conditions_xml": "<t:Conditions/>", "exceptions_xml": ""}'
    )
    actions = '[{"markRead": true}, {"move": 42}]'

    with session_scope(factory) as session:
        alice = _mailbox_id(session, "alice@example.com")
        session.add(
            InboxRule(
                mailbox_id=alice,
                rule_id=rule_id,
                display_name="Newsletters",
                priority=5,
                is_enabled=True,
                is_stop=True,
                conditions_json=conditions,
                actions_json=actions,
            )
        )

    with session_scope(factory) as session:
        row = session.execute(select(InboxRule)).scalar_one()
        assert row.mailbox_id == alice
        assert row.rule_id == rule_id
        assert row.display_name == "Newsletters"
        assert row.priority == 5
        assert row.is_enabled is True
        assert row.is_stop is True
        assert row.conditions_json == conditions
        assert row.actions_json == actions

    # Column defaults (the write path relies on them for absent optional fields).
    with session_scope(factory) as session:
        bob = _mailbox_id(session, "bob@example.com")
        session.add(InboxRule(mailbox_id=bob, rule_id="b" * 32))
    with session_scope(factory) as session:
        defaulted = session.execute(
            select(InboxRule).where(InboxRule.mailbox_id == bob)
        ).scalar_one()
        assert defaulted.display_name == ""
        assert defaulted.priority == 0
        assert defaulted.is_enabled is True
        assert defaulted.is_stop is False
        assert defaulted.conditions_json == "{}"
        assert defaulted.actions_json == "[]"

    # uq_inbox_rule_mailbox_rid: a duplicate rule_id in the SAME mailbox is rejected...
    with pytest.raises(IntegrityError), session_scope(factory) as session:
        session.add(InboxRule(mailbox_id=alice, rule_id=rule_id))

    # ...while the same rule_id in a DIFFERENT mailbox is fine (composite key).
    with session_scope(factory) as session:
        session.add(InboxRule(mailbox_id=bob, rule_id=rule_id))
    with session_scope(factory) as session:
        rows = session.execute(select(InboxRule).where(InboxRule.rule_id == rule_id)).scalars()
        assert sorted(r.mailbox_id for r in rows) == sorted([alice, bob])


# --------------------------------------------------------------------------- #
# Item 02 — GetInboxRules read path
# --------------------------------------------------------------------------- #


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _find(parent: Element, path: str) -> Element:
    node = parent.find(path)
    assert node is not None, f"missing {path}"
    return node


def _alice(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _inbox_fid(session: Session, mailbox_id: int) -> int:
    folder = session.execute(
        select(Folder).where(
            Folder.mailbox_id == mailbox_id,
            Folder.special_role == SpecialFolder.INBOX.value,
        )
    ).scalar_one()
    return folder.fid


def _envelope_json(conditions_xml: str = "", exceptions_xml: str = "", predicate: str = "") -> str:
    return json.dumps(
        {"predicate": predicate, "conditions_xml": conditions_xml, "exceptions_xml": exceptions_xml}
    )


async def test_getinboxrules_echoes_persisted_rule(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """Stored rules round-trip — fields, verbatim sub-XML, actions, and ordering.

    Seeding order is Zeta(5) → Alpha(1) → Beta(1), so the expected response
    order Alpha, Beta, Zeta proves priority ASC is primary and id ASC breaks
    the duplicate-priority tie. Bob's rule pins the ``ctx.mailbox`` scoping.
    """
    conditions = (
        "<t:Conditions><t:ContainsSubjectStrings>"
        "<t:String>news &amp; views</t:String>"
        "</t:ContainsSubjectStrings></t:Conditions>"
    )
    exceptions = (
        "<t:Exceptions><t:ContainsSubjectStrings>"
        "<t:String>digest</t:String>"
        "</t:ContainsSubjectStrings></t:Exceptions>"
    )
    with session_scope(factory) as session:
        alice = _mailbox_id(session, "alice@example.com")
        bob = _mailbox_id(session, "bob@example.com")
        fid = _inbox_fid(session, alice)
        session.add(
            InboxRule(
                mailbox_id=alice,
                rule_id="c" * 32,
                display_name="Zeta",
                priority=5,
                actions_json=json.dumps([{"copy": fid}, {"delete": True}]),
            )
        )
        session.add(
            InboxRule(
                mailbox_id=alice,
                rule_id="a" * 32,
                display_name="Alpha & Co",
                priority=1,
                conditions_json=_envelope_json(conditions, exceptions, "subject:news"),
                actions_json=json.dumps([{"markRead": True}, {"move": fid}]),
            )
        )
        session.add(
            InboxRule(
                mailbox_id=alice,
                rule_id="b" * 32,
                display_name="Beta",
                priority=1,
                is_enabled=False,
                is_stop=True,
                actions_json=json.dumps([{"categorize": ["Red", "Blue"]}, {"stop": True}]),
            )
        )
        session.add(InboxRule(mailbox_id=bob, rule_id="d" * 32, display_name="Bobs"))

    response = await _alice(ews).call("<m:GetInboxRules/>")
    assert response.get("ResponseClass") == "Success"
    rules = _find(response, _m("InboxRules")).findall(_t("Rule"))

    # (priority ASC, id ASC) ordering; Bob's rule is not visible to Alice.
    names = [_find(rule, _t("DisplayName")).text for rule in rules]
    assert names == ["Alpha & Co", "Beta", "Zeta"]
    alpha, beta, zeta = rules

    # First-class columns round-trip.
    assert _find(alpha, _t("RuleId")).text == "a" * 32
    assert _find(alpha, _t("Priority")).text == "1"
    assert _find(alpha, _t("IsEnabled")).text == "true"
    assert _find(alpha, _t("IsInError")).text == "false"
    assert _find(beta, _t("IsEnabled")).text == "false"
    assert _find(zeta, _t("Priority")).text == "5"

    # Conditions/Exceptions re-emitted verbatim from the stored envelope.
    subject = _find(alpha, f"{_t('Conditions')}/{_t('ContainsSubjectStrings')}/{_t('String')}")
    assert subject.text == "news & views"
    exception = _find(alpha, f"{_t('Exceptions')}/{_t('ContainsSubjectStrings')}/{_t('String')}")
    assert exception.text == "digest"
    assert beta.find(_t("Conditions")) is None  # empty envelope → no element

    # Actions rebuilt from actions_json in stored (client-sent) order.
    encoded_fid = encode_folder_id(alice, fid)
    alpha_actions = _find(alpha, _t("Actions"))
    assert [child.tag for child in alpha_actions] == [_t("MarkAsRead"), _t("MoveToFolder")]
    assert _find(alpha_actions, _t("MarkAsRead")).text == "true"
    assert _find(alpha_actions, f"{_t('MoveToFolder')}/{_t('FolderId')}").get("Id") == encoded_fid
    beta_actions = _find(beta, _t("Actions"))
    assert [child.tag for child in beta_actions] == [
        _t("AssignCategories"),
        _t("StopProcessingRules"),
    ]
    categories = _find(beta_actions, _t("AssignCategories")).findall(_t("String"))
    assert [c.text for c in categories] == ["Red", "Blue"]
    assert _find(beta_actions, _t("StopProcessingRules")).text == "true"
    zeta_actions = _find(zeta, _t("Actions"))
    assert [child.tag for child in zeta_actions] == [_t("CopyToFolder"), _t("Delete")]
    assert _find(zeta_actions, f"{_t('CopyToFolder')}/{_t('FolderId')}").get("Id") == encoded_fid
    assert _find(zeta_actions, _t("Delete")).text == "true"


async def test_getinboxrules_response_is_direct_response_message(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """The response is a ResponseMessageType DIRECTLY — no m:ResponseMessages wrapper."""
    with session_scope(factory) as session:
        alice = _mailbox_id(session, "alice@example.com")
        session.add(InboxRule(mailbox_id=alice, rule_id="e" * 32, display_name="Direct"))

    response = await _alice(ews).call("<m:GetInboxRules/>")
    assert response.tag == _m("GetInboxRulesResponse")
    # ResponseClass attr + m:ResponseCode sit on the response element itself...
    assert response.get("ResponseClass") == "Success"
    code = _find(response, _m("ResponseCode"))
    assert code in list(response) and code.text == "NoError"
    assert _find(response, _m("InboxRules")) in list(response)
    # ...and the batch wrapper appears nowhere in the document.
    assert not any(node.tag == _m("ResponseMessages") for node in response.iter())


async def test_getinboxrules_empty_returns_empty_inboxrules(ews: TestClient) -> None:
    """No stored rules → Success with an EMPTY m:InboxRules element."""
    response = await _alice(ews).call("<m:GetInboxRules/>")
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"
    rules_el = _find(response, _m("InboxRules"))
    assert list(rules_el) == []
    # [MS-OXWSRULES] 3.1.4.1.3.2: OutlookRuleBlobExists "MUST be present". No MAPI rule blob is
    # stored, so false is the truthful value (this used to assert the element was omitted).
    assert _find(response, _m("OutlookRuleBlobExists")).text == "false"


# --------------------------------------------------------------------------- #
# Item 03 — UpdateInboxRules write path
# --------------------------------------------------------------------------- #


def _update_rules_body(*operations: str) -> str:
    """An m:UpdateInboxRules request over the given t:*RuleOperation fragments."""
    return (
        "<m:UpdateInboxRules>"
        f"<m:Operations>{''.join(operations)}</m:Operations>"
        "</m:UpdateInboxRules>"
    )


def _create_op(rule_xml: str) -> str:
    return f"<t:CreateRuleOperation><t:Rule>{rule_xml}</t:Rule></t:CreateRuleOperation>"


def _role_fid(session: Session, mailbox_id: int, role: SpecialFolder) -> int:
    folder = session.execute(
        select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.special_role == role.value)
    ).scalar_one()
    return folder.fid


def _alice_rules(session: Session) -> list[InboxRule]:
    alice = _mailbox_id(session, "alice@example.com")
    return list(
        session.scalars(
            select(InboxRule).where(InboxRule.mailbox_id == alice).order_by(InboxRule.priority)
        )
    )


async def test_updateinboxrules_create_then_get_round_trips(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """Create stores the parsed rule — columns, lowered predicate, verbatim
    Conditions/Exceptions, actions in client-sent order — and Get echoes it."""
    with session_scope(factory) as session:
        alice = _mailbox_id(session, "alice@example.com")
        inbox = _inbox_fid(session, alice)
        junk = _role_fid(session, alice, SpecialFolder.JUNK)
    encoded_inbox = encode_folder_id(alice, inbox)

    rule_one = (
        "<t:DisplayName>Newsletters</t:DisplayName>"
        "<t:Priority>3</t:Priority>"
        "<t:IsEnabled>true</t:IsEnabled>"
        "<t:Conditions>"
        "<t:ContainsSubjectStrings><t:String>news flash</t:String></t:ContainsSubjectStrings>"
        "<t:ContainsBodyStrings><t:String>offer</t:String><t:String>sale</t:String>"
        "</t:ContainsBodyStrings>"
        "<t:FromAddresses><t:Address><t:EmailAddress>list@example.com</t:EmailAddress>"
        "</t:Address></t:FromAddresses>"
        "<t:SentToAddresses><t:Address><t:EmailAddress>alice@example.com</t:EmailAddress>"
        "</t:Address></t:SentToAddresses>"
        "<t:HasAttachments>true</t:HasAttachments>"
        "</t:Conditions>"
        "<t:Actions>"
        "<t:MarkAsRead>true</t:MarkAsRead>"
        f'<t:MoveToFolder><t:FolderId Id="{encoded_inbox}"/></t:MoveToFolder>'
        "</t:Actions>"
    )
    rule_two = (
        "<t:DisplayName>Digest</t:DisplayName>"
        "<t:Priority>7</t:Priority>"
        "<t:IsEnabled>false</t:IsEnabled>"
        "<t:Exceptions>"
        "<t:ContainsSubjectStrings><t:String>keep</t:String></t:ContainsSubjectStrings>"
        "</t:Exceptions>"
        "<t:Actions>"
        "<t:AssignCategories><t:String>Red</t:String><t:String>Blue</t:String>"
        "</t:AssignCategories>"
        '<t:CopyToFolder><t:DistinguishedFolderId Id="junkemail"/></t:CopyToFolder>'
        "<t:Delete>true</t:Delete>"
        "<t:StopProcessingRules>true</t:StopProcessingRules>"
        "</t:Actions>"
    )
    response = await _alice(ews).call(
        _update_rules_body(_create_op(rule_one), _create_op(rule_two))
    )
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"

    # The stored rows: server-minted uuid4().hex RuleIds, the lowered AQS
    # predicate string (multi-string children OR-grouped, unsupported
    # HasAttachments skipped), and is_stop from StopProcessingRules.
    with session_scope(factory) as session:
        row_one, row_two = _alice_rules(session)
        assert len(row_one.rule_id) == 32 and set(row_one.rule_id) <= set("0123456789abcdef")
        assert len(row_two.rule_id) == 32 and row_two.rule_id != row_one.rule_id
        envelope_one = json.loads(row_one.conditions_json)
        assert envelope_one["predicate"] == (
            'subject:"news flash" (body:offer OR body:sale) '
            "from:list@example.com to:alice@example.com"
        )
        assert row_one.is_stop is False
        assert json.loads(row_one.actions_json) == [{"markRead": True}, {"move": inbox}]
        envelope_two = json.loads(row_two.conditions_json)
        assert envelope_two["predicate"] == ""
        assert envelope_two["conditions_xml"] == ""
        assert row_two.is_stop is True
        assert json.loads(row_two.actions_json) == [
            {"categorize": ["Red", "Blue"]},
            {"copy": junk},
            {"delete": True},
            {"stop": True},
        ]
        stored_ids = [row_one.rule_id, row_two.rule_id]

    get = await _alice(ews).call("<m:GetInboxRules/>")
    rules = _find(get, _m("InboxRules")).findall(_t("Rule"))
    assert [_find(rule, _t("DisplayName")).text for rule in rules] == ["Newsletters", "Digest"]
    one, two = rules
    assert [_find(rule, _t("RuleId")).text for rule in rules] == stored_ids
    assert _find(one, _t("Priority")).text == "3"
    assert _find(one, _t("IsEnabled")).text == "true"
    assert _find(two, _t("Priority")).text == "7"
    assert _find(two, _t("IsEnabled")).text == "false"

    # Conditions echo with their texts and the unsupported (not lowered) HasAttachments child
    # preserved -- in the order of the t:RulePredicatesType SEQUENCE ([MS-OXWSRULES]), not the
    # order the request listed them in (Subject, Body, From, SentTo, HasAttachments: that order is
    # not valid for the schema, and echoing it made GetInboxRules's answer invalid).
    conditions = _find(one, _t("Conditions"))
    assert [child.tag for child in conditions] == [
        _t("ContainsBodyStrings"),
        _t("ContainsSubjectStrings"),
        _t("FromAddresses"),
        _t("HasAttachments"),
        _t("SentToAddresses"),
    ]
    subject = _find(conditions, f"{_t('ContainsSubjectStrings')}/{_t('String')}")
    assert subject.text == "news flash"
    bodies = _find(conditions, _t("ContainsBodyStrings")).findall(_t("String"))
    assert [body.text for body in bodies] == ["offer", "sale"]
    sender = _find(conditions, f"{_t('FromAddresses')}/{_t('Address')}/{_t('EmailAddress')}")
    assert sender.text == "list@example.com"
    assert _find(conditions, _t("HasAttachments")).text == "true"
    assert one.find(_t("Exceptions")) is None
    assert two.find(_t("Conditions")) is None
    exception = _find(two, f"{_t('Exceptions')}/{_t('ContainsSubjectStrings')}/{_t('String')}")
    assert exception.text == "keep"

    # Actions echo in client-sent order.
    one_actions = _find(one, _t("Actions"))
    assert [child.tag for child in one_actions] == [_t("MarkAsRead"), _t("MoveToFolder")]
    move_id = _find(one_actions, f"{_t('MoveToFolder')}/{_t('FolderId')}").get("Id")
    assert move_id == encoded_inbox
    two_actions = _find(two, _t("Actions"))
    assert [child.tag for child in two_actions] == [
        _t("AssignCategories"),
        _t("CopyToFolder"),
        _t("Delete"),
        _t("StopProcessingRules"),
    ]
    copy_id = _find(two_actions, f"{_t('CopyToFolder')}/{_t('FolderId')}").get("Id")
    assert copy_id == encode_folder_id(alice, junk)


async def test_updateinboxrules_set_mutates_priority_and_enabled(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """Set is field-mutate on the row keyed by RuleId: fields present change,
    absent fields and the RuleId itself stay untouched."""
    rule_id = "5" * 32
    conditions = _envelope_json("<t:Conditions/>", "", "subject:keep")
    with session_scope(factory) as session:
        alice = _mailbox_id(session, "alice@example.com")
        session.add(
            InboxRule(
                mailbox_id=alice,
                rule_id=rule_id,
                display_name="Keep",
                priority=1,
                is_enabled=True,
                conditions_json=conditions,
                actions_json='[{"markRead": true}]',
            )
        )

    set_op = (
        "<t:SetRuleOperation><t:Rule>"
        f"<t:RuleId>{rule_id}</t:RuleId>"
        "<t:Priority>9</t:Priority>"
        "<t:IsEnabled>false</t:IsEnabled>"
        "</t:Rule></t:SetRuleOperation>"
    )
    response = await _alice(ews).call(_update_rules_body(set_op))
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"

    with session_scope(factory) as session:
        row = session.execute(select(InboxRule)).scalar_one()
        assert row.rule_id == rule_id  # immutable across Set
        assert row.priority == 9
        assert row.is_enabled is False
        assert row.display_name == "Keep"  # absent fields untouched
        assert row.conditions_json == conditions
        assert row.actions_json == '[{"markRead": true}]'


async def test_updateinboxrules_delete_removes_rule(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    with session_scope(factory) as session:
        alice = _mailbox_id(session, "alice@example.com")
        session.add(InboxRule(mailbox_id=alice, rule_id="a" * 32, display_name="Doomed"))
        session.add(InboxRule(mailbox_id=alice, rule_id="b" * 32, display_name="Kept"))

    delete_op = f"<t:DeleteRuleOperation><t:RuleId>{'a' * 32}</t:RuleId></t:DeleteRuleOperation>"
    response = await _alice(ews).call(_update_rules_body(delete_op))
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"

    with session_scope(factory) as session:
        row = session.execute(select(InboxRule)).scalar_one()
        assert row.rule_id == "b" * 32
        assert row.display_name == "Kept"


# --------------------------------------------------------------------------- #
# ForwardToRecipients / ForwardAsAttachmentToRecipients round-trip
# --------------------------------------------------------------------------- #


def _forward_addresses_xml(*addresses: str) -> str:
    """One ``t:Address`` (EmailAddressType) child per recipient — the
    ArrayOfEmailAddressesType shape ForwardToRecipients/ForwardAsAttachment-
    ToRecipients use per [MS-OXWSRULES] (Microsoft Learn ForwardToRecipients:
    ``<ForwardToRecipients><Address/></ForwardToRecipients>``), the SAME shape as
    the FromAddresses/SentToAddresses *conditions*, NOT the ``t:Mailbox``-per-
    entry ArrayOfRecipientsType a MessageType's ToRecipients uses."""
    return "".join(
        f"<t:Address><t:EmailAddress>{a}</t:EmailAddress></t:Address>" for a in addresses
    )


async def test_updateinboxrules_forward_actions_create_then_get_round_trips(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """Create stores ForwardToRecipients/ForwardAsAttachmentToRecipients as
    {"forward": [...]}/{"forwardAsAttachment": [...]} in actions_json
    (both are admitted), and GetInboxRules echoes them as t:Address/t:EmailAddress
    children — a RedirectToRecipients sibling rule still declines typed."""
    forward_rule = (
        "<t:DisplayName>Forward</t:DisplayName>"
        "<t:Actions>"
        f"<t:ForwardToRecipients>{_forward_addresses_xml('a@example.net', 'b@example.net')}"
        "</t:ForwardToRecipients>"
        "</t:Actions>"
    )
    attach_rule = (
        "<t:DisplayName>ForwardAttach</t:DisplayName>"
        "<t:Actions>"
        f"<t:ForwardAsAttachmentToRecipients>{_forward_addresses_xml('c@example.net')}"
        "</t:ForwardAsAttachmentToRecipients>"
        "</t:Actions>"
    )
    response = await _alice(ews).call(
        _update_rules_body(_create_op(forward_rule), _create_op(attach_rule))
    )
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"

    with session_scope(factory) as session:
        row_forward, row_attach = _alice_rules(session)
        assert json.loads(row_forward.actions_json) == [
            {"forward": ["a@example.net", "b@example.net"]}
        ]
        assert json.loads(row_attach.actions_json) == [{"forwardAsAttachment": ["c@example.net"]}]

    get = await _alice(ews).call("<m:GetInboxRules/>")
    rules = _find(get, _m("InboxRules")).findall(_t("Rule"))
    forward_el, attach_el = rules

    forward_action = _find(_find(forward_el, _t("Actions")), _t("ForwardToRecipients"))
    addresses = forward_action.findall(_t("Address"))
    assert [_find(addr, _t("EmailAddress")).text for addr in addresses] == [
        "a@example.net",
        "b@example.net",
    ]

    attach_action = _find(_find(attach_el, _t("Actions")), _t("ForwardAsAttachmentToRecipients"))
    (attach_addr,) = attach_action.findall(_t("Address"))
    assert _find(attach_addr, _t("EmailAddress")).text == "c@example.net"

    # A RedirectToRecipients sibling in the SAME batch still declines typed —
    # the accept-list narrowly admits only the two forward actions.
    redirect_rule = (
        "<t:DisplayName>Redirect</t:DisplayName>"
        f"<t:Actions><t:RedirectToRecipients>{_forward_addresses_xml('evil@example.net')}"
        "</t:RedirectToRecipients></t:Actions>"
    )
    response = await _alice(ews).call(_update_rules_body(_create_op(redirect_rule)))
    assert response.get("ResponseClass") == "Error"
    assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"
    with session_scope(factory) as session:
        assert len(_alice_rules(session)) == 2  # the redirect rollback added nothing


async def test_updateinboxrules_forward_empty_recipients_rejected_typed(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """A forward action with no usable recipient is a typed ErrorInvalidRule —
    an accepted rule that could never forward anywhere would be a correctness
    lie, same as the accept-list rejection itself."""
    empty_rule = (
        "<t:DisplayName>Empty</t:DisplayName><t:Actions><t:ForwardToRecipients/></t:Actions>"
    )
    response = await _alice(ews).call(_update_rules_body(_create_op(empty_rule)))
    assert response.get("ResponseClass") == "Error"
    assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"

    with session_scope(factory) as session:
        assert session.execute(select(InboxRule)).scalars().all() == []


async def test_updateinboxrules_redirect_rejected_typed_without_srs(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """Against the config-less ``ews`` app (SRS off), RedirectToRecipients is a
    typed accept-list reject — ErrorInvalidRule with the batch rolled back —
    never a silent drop or an inert stored rule. (ForwardToRecipients/
    ForwardAsAttachmentToRecipients are no longer on this list — they are admitted
    unconditionally. ServerReplyWithMessage is not on this list
    either — it is admitted unconditionally; see the round-trip tests below.
    RedirectToRecipients is SRS-gated, not unconditionally declined;
    see the ``ews_srs``-fixture tests below for the admitted case.)"""
    forbidden = (
        "<t:RedirectToRecipients><t:Address>"
        "<t:EmailAddress>evil@example.net</t:EmailAddress>"
        "</t:Address></t:RedirectToRecipients>"
    )
    rule_xml = (
        "<t:DisplayName>Leak</t:DisplayName>"
        # A valid sibling action does not launder the forbidden one.
        f"<t:Actions><t:MarkAsRead>true</t:MarkAsRead>{forbidden}</t:Actions>"
    )
    response = await _alice(ews).call(_update_rules_body(_create_op(rule_xml)))
    assert response.get("ResponseClass") == "Error"
    assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"

    with session_scope(factory) as session:
        assert session.execute(select(InboxRule)).scalars().all() == []


# --------------------------------------------------------------------------- #
# ServerReplyWithMessage (static accept-list, ItemIdType action)
# --------------------------------------------------------------------------- #


async def test_updateinboxrules_replywithmessage_create_then_get_round_trips(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """Create stores ServerReplyWithMessage as {"replyWithMessage": <itemId>}
    (the RAW opaque wire Id, ChangeKey dropped — resolved by Id alone,
    consistent with the rest of the codebase), and GetInboxRules echoes it as
    a bare ``t:ServerReplyWithMessage Id="..."`` element — admitted
    UNCONDITIONALLY, against the config-less ``ews`` app (no SRS needed: it
    composes FROM the mailbox owner, like forward)."""
    rule_xml = (
        "<t:DisplayName>Autoreply</t:DisplayName>"
        '<t:Actions><t:ServerReplyWithMessage Id="AAMkAGI=" ChangeKey="CK1"/></t:Actions>'
    )
    response = await _alice(ews).call(_update_rules_body(_create_op(rule_xml)))
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"

    with session_scope(factory) as session:
        (row,) = _alice_rules(session)
        assert json.loads(row.actions_json) == [{"replyWithMessage": "AAMkAGI="}]

    get = await _alice(ews).call("<m:GetInboxRules/>")
    (rule_el,) = _find(get, _m("InboxRules")).findall(_t("Rule"))
    reply_action = _find(_find(rule_el, _t("Actions")), _t("ServerReplyWithMessage"))
    assert reply_action.get("Id") == "AAMkAGI="
    assert reply_action.get("ChangeKey") is None  # dropped, resolved by Id alone


async def test_updateinboxrules_replywithmessage_empty_id_rejected_typed(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """A ServerReplyWithMessage with a missing/empty Id is a typed
    ErrorInvalidRule (batch rollback) — an accepted rule that could never
    reply is the same correctness lie the accept-list otherwise prevents."""
    for forbidden in ('<t:ServerReplyWithMessage Id="" />', "<t:ServerReplyWithMessage/>"):
        rule_xml = (
            "<t:DisplayName>Broken</t:DisplayName>"
            f"<t:Actions><t:MarkAsRead>true</t:MarkAsRead>{forbidden}</t:Actions>"
        )
        response = await _alice(ews).call(_update_rules_body(_create_op(rule_xml)))
        assert response.get("ResponseClass") == "Error"
        assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"

    with session_scope(factory) as session:
        assert session.execute(select(InboxRule)).scalars().all() == []


async def test_updateinboxrules_replywithmessage_quote_in_id_round_trips(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """A ServerReplyWithMessage Id containing ``"`` (plus ``&``/``<``/``>``)
    must round-trip through Create -> Get WITHOUT corrupting the
    GetInboxRules response.

    ``xml.sax.saxutils.escape`` escapes only ``&``/``<``/``>`` — NOT ``"`` —
    so serializing this client-supplied, verbatim-stored ``Id`` attribute
    with ``escape()`` instead of ``quoteattr()`` breaks the Id attribute's
    own delimiters and makes every subsequent GetInboxRules response for the
    mailbox permanently unparseable (the bug this test pins). ``quoteattr()``
    both escapes the value AND supplies its own surrounding quotes.
    """
    item_id = 'AA"BB&CC<DD>EE'
    rule_xml = (
        "<t:DisplayName>Autoreply</t:DisplayName>"
        f"<t:Actions><t:ServerReplyWithMessage Id={quoteattr(item_id)}/></t:Actions>"
    )
    response = await _alice(ews).call(_update_rules_body(_create_op(rule_xml)))
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"

    with session_scope(factory) as session:
        (row,) = _alice_rules(session)
        assert json.loads(row.actions_json) == [{"replyWithMessage": item_id}]

    # The load-bearing assertion: EwsClient.call() runs the response body
    # through defusedxml's ElementTree parser end to end. Pre-fix, the raw
    # `"` inside the Id attribute breaks the response's well-formedness, so
    # this call() would raise a parse error instead of returning — simply
    # getting a parsed Element back here IS the regression test.
    get = await _alice(ews).call("<m:GetInboxRules/>")
    (rule_el,) = _find(get, _m("InboxRules")).findall(_t("Rule"))
    reply_action = _find(_find(rule_el, _t("Actions")), _t("ServerReplyWithMessage"))
    assert reply_action.get("Id") == item_id


# --------------------------------------------------------------------------- #
# RedirectToRecipients (SRS-gated dynamic admission)
# --------------------------------------------------------------------------- #


async def test_updateinboxrules_redirect_admitted_when_srs_configured(
    factory: sessionmaker[Session], ews_srs: TestClient
) -> None:
    """Against the ``ews_srs`` app (config carries srs_secret + srs_domain),
    RedirectToRecipients is ADMITTED: Create stores {"redirect": [...]} and
    GetInboxRules echoes it as t:Address/t:EmailAddress children — the SAME
    ArrayOfEmailAddressesType shape ForwardToRecipients uses."""
    redirect_rule = (
        "<t:DisplayName>Redirect</t:DisplayName>"
        "<t:Actions>"
        f"<t:RedirectToRecipients>{_forward_addresses_xml('a@example.net', 'b@example.net')}"
        "</t:RedirectToRecipients>"
        "</t:Actions>"
    )
    response = await _alice(ews_srs).call(_update_rules_body(_create_op(redirect_rule)))
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"

    with session_scope(factory) as session:
        (row,) = _alice_rules(session)
        assert json.loads(row.actions_json) == [{"redirect": ["a@example.net", "b@example.net"]}]

    get = await _alice(ews_srs).call("<m:GetInboxRules/>")
    (rule_el,) = _find(get, _m("InboxRules")).findall(_t("Rule"))
    redirect_action = _find(_find(rule_el, _t("Actions")), _t("RedirectToRecipients"))
    addresses = redirect_action.findall(_t("Address"))
    assert [_find(addr, _t("EmailAddress")).text for addr in addresses] == [
        "a@example.net",
        "b@example.net",
    ]


async def test_updateinboxrules_redirect_empty_recipients_rejected_typed_even_with_srs(
    factory: sessionmaker[Session], ews_srs: TestClient
) -> None:
    """Same empty-recipient rejection as forward (module docstring), even
    once SRS makes RedirectToRecipients otherwise admissible."""
    empty_rule = (
        "<t:DisplayName>Empty</t:DisplayName><t:Actions><t:RedirectToRecipients/></t:Actions>"
    )
    response = await _alice(ews_srs).call(_update_rules_body(_create_op(empty_rule)))
    assert response.get("ResponseClass") == "Error"
    assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"

    with session_scope(factory) as session:
        assert session.execute(select(InboxRule)).scalars().all() == []


async def test_updateinboxrules_unknown_ruleid_rule_not_found(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    unknown = "f" * 32
    set_op = (
        "<t:SetRuleOperation><t:Rule>"
        f"<t:RuleId>{unknown}</t:RuleId><t:Priority>2</t:Priority>"
        "</t:Rule></t:SetRuleOperation>"
    )
    response = await _alice(ews).call(_update_rules_body(set_op))
    assert response.get("ResponseClass") == "Error"
    assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"

    delete_op = f"<t:DeleteRuleOperation><t:RuleId>{unknown}</t:RuleId></t:DeleteRuleOperation>"
    response = await _alice(ews).call(_update_rules_body(delete_op))
    assert response.get("ResponseClass") == "Error"
    assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"

    with session_scope(factory) as session:
        assert session.execute(select(InboxRule)).scalars().all() == []


async def test_updateinboxrules_batch_all_or_nothing(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """A valid Create followed by an invalid op in ONE m:Operations set rolls
    the WHOLE batch back — zero rows persist ([MS-OXWSRULES] §3.1.4.2)."""
    valid_create = _create_op(
        "<t:DisplayName>Valid</t:DisplayName>"
        "<t:Actions><t:MarkAsRead>true</t:MarkAsRead></t:Actions>"
    )
    invalid_delete = (
        f"<t:DeleteRuleOperation><t:RuleId>{'f' * 32}</t:RuleId></t:DeleteRuleOperation>"
    )
    response = await _alice(ews).call(_update_rules_body(valid_create, invalid_delete))
    assert response.get("ResponseClass") == "Error"
    assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"

    with session_scope(factory) as session:
        assert session.execute(select(InboxRule)).scalars().all() == []


async def test_updateinboxrules_response_is_direct_response_message(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """The response is a ResponseMessageType DIRECTLY — no m:ResponseMessages wrapper."""
    create = _create_op("<t:DisplayName>Direct</t:DisplayName>")
    response = await _alice(ews).call(_update_rules_body(create))
    assert response.tag == _m("UpdateInboxRulesResponse")
    # ResponseClass attr + m:ResponseCode sit on the response element itself...
    assert response.get("ResponseClass") == "Success"
    code = _find(response, _m("ResponseCode"))
    assert code in list(response) and code.text == "NoError"
    # ...and the batch wrapper appears nowhere in the document.
    assert not any(node.tag == _m("ResponseMessages") for node in response.iter())


# --------------------------------------------------------------------------- #
# Condition accept-then-widen guard (the audit fix)
#
# UpdateInboxRules must never accept a rule whose t:Conditions had children
# but lowered to an EMPTY predicate — rules/engine.py reads an empty
# predicate as MATCH-ALL, so accepting that shape would silently turn e.g.
# "delete High-Importance mail from my boss" into "delete EVERYTHING". A rule
# with NO t:Conditions at all, or an EMPTY <t:Conditions/>, is the legitimate
# unconditional case and must stay accepted — the discriminator is "had
# children but lowered to nothing", not "predicate is empty".
#
# t:Exceptions is handled differently and deliberately does NOT get this
# admission-time rejection at any size: nothing under it is ever lowered or
# evaluated, so it is always accepted and byte-round-tripped (see
# test_updateinboxrules_exceptions_with_children_accepted_and_round_trips
# below) while rules/engine.py::compile_rule_predicate makes any such stored
# rule fail closed (never-match, i.e. safely INERT rather than over-broad) at
# evaluation time instead — see that module's docstring for the reasoning.
# --------------------------------------------------------------------------- #


async def test_updateinboxrules_all_unsupported_conditions_rejected_typed(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """t:Conditions whose every child is unsupported (``t:Importance``,
    ``t:ContainsSenderStrings`` — neither is in ``_CONDITION_FIELDS``) lowers
    to an EMPTY predicate. Accepting that would silently turn "delete
    High-Importance mail from my boss" into "delete EVERYTHING" (an empty
    predicate reads as match-all at delivery time). The batch is rejected
    typed instead, and nothing persists."""
    rule_xml = (
        "<t:DisplayName>ImportantFromBoss</t:DisplayName>"
        "<t:Conditions>"
        "<t:Importance>High</t:Importance>"
        "<t:ContainsSenderStrings><t:String>boss</t:String></t:ContainsSenderStrings>"
        "</t:Conditions>"
        "<t:Actions><t:Delete>true</t:Delete></t:Actions>"
    )
    response = await _alice(ews).call(_update_rules_body(_create_op(rule_xml)))
    assert response.get("ResponseClass") == "Error"
    assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"

    with session_scope(factory) as session:
        assert session.execute(select(InboxRule)).scalars().all() == []


async def test_updateinboxrules_all_unsupported_conditions_rejected_batch_rollback(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """All-or-nothing proof: a VALID sibling Create in the SAME Operations
    batch does not launder the unsupported-only rule through — the whole
    savepoint rolls back, zero rows persist ([MS-OXWSRULES] §3.1.4.2)."""
    valid = _create_op(
        "<t:DisplayName>Valid</t:DisplayName>"
        "<t:Actions><t:MarkAsRead>true</t:MarkAsRead></t:Actions>"
    )
    unsupported_only = _create_op(
        "<t:DisplayName>ImportantOnly</t:DisplayName>"
        "<t:Conditions><t:Importance>High</t:Importance></t:Conditions>"
        "<t:Actions><t:Delete>true</t:Delete></t:Actions>"
    )
    response = await _alice(ews).call(_update_rules_body(valid, unsupported_only))
    assert response.get("ResponseClass") == "Error"
    assert _find(response, _m("ResponseCode")).text == "ErrorInboxRulesValidationError"

    with session_scope(factory) as session:
        assert session.execute(select(InboxRule)).scalars().all() == []


async def test_updateinboxrules_exceptions_with_children_accepted_and_round_trips(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """t:Exceptions is captured verbatim but NEVER lowered or evaluated at
    all — UNLIKE t:Conditions, that does NOT make it a typed admission
    reject: this module deliberately accepts a non-empty t:Exceptions, at
    any size, and echoes it byte-faithfully via GetInboxRules, exactly as it
    already does for any other unsupported-but-round-tripped condition
    shape. "delete everything EXCEPT from my boss" is not silently widened
    into "delete everything" by this acceptance — the stored rule is made
    safely INERT (never fires) by rules/engine.py::compile_rule_predicate's
    own never-match guard against a non-empty exceptions_xml, which is the
    sole and sufficient protection for this case (see that module's
    docstring; test_rule_stored_row_with_unevaluated_exceptions_does_not_fire
    in tests/rules/test_delivery_rules.py is the load-bearing proof of it)."""
    rule_xml = (
        "<t:DisplayName>DeleteExceptBoss</t:DisplayName>"
        "<t:Exceptions>"
        "<t:FromAddresses><t:Address><t:EmailAddress>boss@example.com</t:EmailAddress>"
        "</t:Address></t:FromAddresses>"
        "</t:Exceptions>"
        "<t:Actions><t:Delete>true</t:Delete></t:Actions>"
    )
    response = await _alice(ews).call(_update_rules_body(_create_op(rule_xml)))
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"

    with session_scope(factory) as session:
        (row,) = _alice_rules(session)
        envelope = json.loads(row.conditions_json)
        assert envelope["exceptions_xml"] != ""

    get = await _alice(ews).call("<m:GetInboxRules/>")
    (rule_el,) = _find(get, _m("InboxRules")).findall(_t("Rule"))
    sender = _find(
        rule_el, f"{_t('Exceptions')}/{_t('FromAddresses')}/{_t('Address')}/{_t('EmailAddress')}"
    )
    assert sender.text == "boss@example.com"


async def test_updateinboxrules_no_or_empty_conditions_still_accepted_unconditional(
    factory: sessionmaker[Session], ews: TestClient
) -> None:
    """Regression fence for the legitimate unconditional rule: a rule with NO
    t:Conditions element at all, or with an EMPTY ``<t:Conditions/>``, is NOT
    the "had children but lowered to nothing" shape the guard above rejects
    — both are still accepted and stored as match-all
    ([MS-OXWSRULES]: no Conditions means unconditional), exactly as before
    this fix."""
    no_conditions = _create_op(
        "<t:DisplayName>NoConditions</t:DisplayName>"
        "<t:Actions><t:MarkAsRead>true</t:MarkAsRead></t:Actions>"
    )
    empty_conditions = _create_op(
        "<t:DisplayName>EmptyConditions</t:DisplayName>"
        "<t:Conditions/>"
        "<t:Actions><t:MarkAsRead>true</t:MarkAsRead></t:Actions>"
    )
    response = await _alice(ews).call(_update_rules_body(no_conditions, empty_conditions))
    assert response.get("ResponseClass") == "Success"
    assert _find(response, _m("ResponseCode")).text == "NoError"

    with session_scope(factory) as session:
        rows = _alice_rules(session)
        assert len(rows) == 2
        for row in rows:
            envelope = json.loads(row.conditions_json)
            assert envelope.get("predicate", "") == ""  # match-all, not rejected
