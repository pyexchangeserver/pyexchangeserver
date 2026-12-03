"""Inbox-rule errors are the specification's, and GetInboxRules is complete and in order.

[MS-OXWSRULES] §3.1.4.2: a rule operation that fails validation is answered with
``ErrorInboxRulesValidationError`` and ``m:RuleOperationErrors`` -- one ``t:RuleOperationError`` per
failed operation (its index in the request) with the ``FieldURI`` that failed, an ``ErrorCode`` from
``RuleValidationErrorCodeType``, a message and the ``FieldValue``. The server used to answer
``ErrorInvalidRule`` / ``ErrorRuleNotFound``, which are not in ``ResponseCodeType`` (a .NET client
cannot deserialize them). ``GetInboxRules`` "MUST" carry ``OutlookRuleBlobExists`` (false: no blob
is stored) and now serves conditions and actions in the schema's sequence order.
Every response is validated against the [MS-OXWSRULES] schema (tests/schemas/ews-spec) by the hook.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    InboxRule,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rules.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory, config=None)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def ews_srs(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rules_srs.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    config = Config(srs_secret="test-srs-secret", srs_domain="example.com")
    client = TestClient(TestServer(build_ews_app(factory, config=config)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _alice(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _update(*operations: str) -> str:
    body = "".join(operations)
    return f"<m:UpdateInboxRules><m:Operations>{body}</m:Operations></m:UpdateInboxRules>"


def _create(rule_xml: str) -> str:
    return f"<t:CreateRuleOperation><t:Rule>{rule_xml}</t:Rule></t:CreateRuleOperation>"


def _errors(response: Element) -> list[tuple[int, str, str, str]]:
    """``(OperationIndex, FieldURI, ErrorCode, FieldValue)`` of every t:Error, in order."""
    out: list[tuple[int, str, str, str]] = []
    for operation in response.findall(f"{_m('RuleOperationErrors')}/{_t('RuleOperationError')}"):
        index = int(operation.findtext(_t("OperationIndex")) or "-1")
        for error in operation.findall(f"{_t('ValidationErrors')}/{_t('Error')}"):
            assert error.findtext(_t("ErrorMessage")), "every validation error has its message"
            out.append(
                (
                    index,
                    error.findtext(_t("FieldURI")) or "",
                    error.findtext(_t("ErrorCode")) or "",
                    error.findtext(_t("FieldValue")) or "",
                )
            )
    return out


def _rule_count(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return len(session.scalars(select(InboxRule)).all())


# --------------------------------------------------------------------------- #
# GetInboxRules
# --------------------------------------------------------------------------- #


async def test_get_inbox_rules_always_says_whether_a_blob_exists(ews: Fixture) -> None:
    """[MS-OXWSRULES] 3.1.4.1.3.2: OutlookRuleBlobExists "MUST be present". It is false (no MAPI
    rule blob is stored), and it comes before InboxRules, with or without rules."""
    _factory, client = ews
    empty = await _alice(client).call("<m:GetInboxRules/>")
    assert empty.findtext(_m("OutlookRuleBlobExists")) == "false"
    assert [child.tag for child in empty][-2:] == [_m("OutlookRuleBlobExists"), _m("InboxRules")]

    await _alice(client).call(
        _update(
            _create(
                "<t:DisplayName>Mark</t:DisplayName><t:Priority>1</t:Priority>"
                "<t:Actions><t:MarkAsRead>true</t:MarkAsRead></t:Actions>"
            )
        )
    )
    full = await _alice(client).call("<m:GetInboxRules/>")
    assert full.findtext(_m("OutlookRuleBlobExists")) == "false"
    assert len(full.findall(f"{_m('InboxRules')}/{_t('Rule')}")) == 1


async def test_get_inbox_rules_serves_conditions_and_actions_in_schema_order(
    ews: Fixture,
) -> None:
    """t:RulePredicatesType and t:RuleActionsType are xs:sequences: a request that listed its
    children in another order gets them back in the order a schema-validating client accepts."""
    _factory, client = ews
    rule = (
        "<t:DisplayName>Order</t:DisplayName><t:Priority>1</t:Priority>"
        "<t:Conditions>"
        "<t:SentToAddresses><t:Address><t:EmailAddress>me@example.com</t:EmailAddress></t:Address>"
        "</t:SentToAddresses>"
        "<t:HasAttachments>true</t:HasAttachments>"
        "<t:ContainsSubjectStrings><t:String>report</t:String></t:ContainsSubjectStrings>"
        "</t:Conditions>"
        "<t:Actions><t:StopProcessingRules>true</t:StopProcessingRules>"
        "<t:MarkAsRead>true</t:MarkAsRead><t:Delete>true</t:Delete></t:Actions>"
    )
    await _alice(client).call(_update(_create(rule)))
    got = await _alice(client).call("<m:GetInboxRules/>")
    (served,) = got.findall(f"{_m('InboxRules')}/{_t('Rule')}")
    conditions = served.find(_t("Conditions"))
    actions = served.find(_t("Actions"))
    assert conditions is not None and actions is not None
    assert [c.tag for c in conditions] == [
        _t("ContainsSubjectStrings"),
        _t("HasAttachments"),
        _t("SentToAddresses"),
    ]
    assert [a.tag for a in actions] == [_t("Delete"), _t("MarkAsRead"), _t("StopProcessingRules")]


# --------------------------------------------------------------------------- #
# UpdateInboxRules validation errors
# --------------------------------------------------------------------------- #


async def test_an_unknown_rule_id_is_a_rule_not_found_validation_error(ews: Fixture) -> None:
    factory, client = ews
    unknown = "f" * 32
    response = await _alice(client).call(
        _update(
            _create("<t:DisplayName>ok</t:DisplayName>"),
            f"<t:DeleteRuleOperation><t:RuleId>{unknown}</t:RuleId></t:DeleteRuleOperation>",
        )
    )
    assert response.get("ResponseClass") == "Error"
    assert response.findtext(_m("ResponseCode")) == "ErrorInboxRulesValidationError"
    assert response.findtext(_m("MessageText"))
    assert _errors(response) == [(1, "RuleId", "RuleNotFound", unknown)]
    assert _rule_count(factory) == 0  # the valid first operation was rolled back with it


async def test_every_failing_operation_of_the_batch_is_reported(ews: Fixture) -> None:
    factory, client = ews
    response = await _alice(client).call(
        _update(
            f"<t:DeleteRuleOperation><t:RuleId>{'a' * 32}</t:RuleId></t:DeleteRuleOperation>",
            _create("<t:DisplayName>fine</t:DisplayName>"),
            "<t:SetRuleOperation><t:Rule>"
            f"<t:RuleId>{'b' * 32}</t:RuleId>"
            "</t:Rule></t:SetRuleOperation>",
        )
    )
    assert _errors(response) == [
        (0, "RuleId", "RuleNotFound", "a" * 32),
        (2, "RuleId", "RuleNotFound", "b" * 32),
    ]
    assert _rule_count(factory) == 0


async def test_a_redirect_without_srs_is_an_unsupported_rule_on_its_action(ews: Fixture) -> None:
    _factory, client = ews
    response = await _alice(client).call(
        _update(
            _create(
                "<t:DisplayName>Leak</t:DisplayName><t:Actions><t:RedirectToRecipients>"
                "<t:Address><t:EmailAddress>x@example.net</t:EmailAddress></t:Address>"
                "</t:RedirectToRecipients></t:Actions>"
            )
        )
    )
    assert _errors(response) == [(0, "Action:RedirectToRecipients", "UnsupportedRule", "")]


async def test_a_forward_without_a_recipient_is_a_missing_parameter(ews: Fixture) -> None:
    _factory, client = ews
    response = await _alice(client).call(
        _update(
            _create(
                "<t:DisplayName>Nobody</t:DisplayName>"
                "<t:Actions><t:ForwardToRecipients/></t:Actions>"
            )
        )
    )
    assert _errors(response) == [(0, "Action:ForwardToRecipients", "MissingParameter", "")]


async def test_a_redirect_without_a_recipient_is_still_a_missing_parameter_with_srs(
    ews_srs: Fixture,
) -> None:
    _factory, client = ews_srs
    response = await _alice(client).call(
        _update(
            _create(
                "<t:DisplayName>Nobody</t:DisplayName>"
                "<t:Actions><t:RedirectToRecipients/></t:Actions>"
            )
        )
    )
    assert _errors(response) == [(0, "Action:RedirectToRecipients", "MissingParameter", "")]


async def test_a_folder_that_does_not_exist_names_the_folder_id(ews: Fixture) -> None:
    _factory, client = ews
    response = await _alice(client).call(
        _update(
            _create(
                "<t:DisplayName>Nowhere</t:DisplayName><t:Actions><t:MoveToFolder>"
                '<t:FolderId Id="not-a-folder"/></t:MoveToFolder></t:Actions>'
            )
        )
    )
    assert _errors(response) == [(0, "Action:MoveToFolder", "FolderDoesNotExist", "not-a-folder")]


async def test_a_reply_template_without_an_id_is_a_missing_parameter(ews: Fixture) -> None:
    _factory, client = ews
    response = await _alice(client).call(
        _update(
            _create(
                "<t:DisplayName>Reply</t:DisplayName>"
                "<t:Actions><t:ServerReplyWithMessage/></t:Actions>"
            )
        )
    )
    assert _errors(response) == [(0, "Action:ServerReplyWithMessage", "MissingParameter", "")]


async def test_a_priority_that_is_not_a_number_is_an_invalid_value(ews: Fixture) -> None:
    _factory, client = ews
    response = await _alice(client).call(
        _update(_create("<t:DisplayName>x</t:DisplayName><t:Priority>first</t:Priority>"))
    )
    assert _errors(response) == [(0, "Priority", "InvalidValue", "first")]


async def test_conditions_the_server_cannot_evaluate_are_named(ews: Fixture) -> None:
    """A rule whose every condition is unsupported would match everything; the error names the
    first such condition."""
    factory, client = ews
    response = await _alice(client).call(
        _update(
            _create(
                "<t:DisplayName>Important</t:DisplayName>"
                "<t:Conditions><t:Importance>High</t:Importance></t:Conditions>"
                "<t:Actions><t:Delete>true</t:Delete></t:Actions>"
            )
        )
    )
    assert _errors(response) == [(0, "Condition:Importance", "UnsupportedRule", "")]
    assert _rule_count(factory) == 0


async def test_a_create_without_a_rule_is_a_missing_parameter(ews: Fixture) -> None:
    _factory, client = ews
    response = await _alice(client).call(_update("<t:CreateRuleOperation/>"))
    assert _errors(response) == [(0, "RuleId", "MissingParameter", "")]


async def test_a_successful_update_has_no_errors(ews: Fixture) -> None:
    factory, client = ews
    response = await _alice(client).call(
        _update(_create("<t:DisplayName>fine</t:DisplayName><t:Priority>1</t:Priority>"))
    )
    assert response.get("ResponseClass") == "Success"
    assert response.find(_m("RuleOperationErrors")) is None
    assert _rule_count(factory) == 1
