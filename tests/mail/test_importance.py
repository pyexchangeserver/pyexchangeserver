"""Importance read from the mail itself, on both protocols.

[MS-OXCMAIL] 2.1.3.2.7 / RFC 2156: ``Importance`` / ``X-Priority`` / ``Priority`` /
``X-MSMail-Priority`` say it; EWS ``t:Importance`` and EAS ``email:Importance`` ([MS-ASEMAIL]
2.2.2.38) both answer with what the message states, and a value a client SET wins over the header.
"""

from __future__ import annotations

from email.parser import BytesParser

import pytest

from pyexchangeserver.compose import header_importance, message_importance
from pyexchangeserver.eas.dataclasses.email import _store_importance, importance_of
from pyexchangeserver.store import Item, ItemProperty


def _item(*headers: str, props: dict[str, str] | None = None) -> Item:
    raw = ("\r\n".join([*headers, "Subject: s", "", "body", ""])).encode()
    item = Item(message_class="IPM.Note", subject="s")
    item.mime_blob = raw
    for key, value in (props or {}).items():
        item.properties.append(ItemProperty(prop_key=key, prop_type=0x1F, value_text=value))
    return item


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (["Importance: high"], "High"),
        (["Importance: Low"], "Low"),
        (["Importance: normal", "X-Priority: 1"], "Normal"),  # Importance is read first
        (["X-Priority: 1 (Highest)"], "High"),
        (["X-Priority: 2"], "High"),
        (["X-Priority: 3 (Normal)", "X-MSMail-Priority: High"], "Normal"),
        (["X-Priority: 4"], "Low"),
        (["X-Priority: 5 (Lowest)"], "Low"),
        (["Priority: urgent"], "High"),
        (["Priority: non-urgent"], "Low"),
        (["Priority: normal"], "Normal"),
        (["X-MSMail-Priority: High"], "High"),
        (["X-MSMail-Priority: Low"], "Low"),
        (["X-MSMail-Priority: Normal"], "Normal"),
        (["X-Priority: junk"], "Normal"),
        ([], "Normal"),
    ],
)
def test_i1_header_order(headers: list[str], expected: str) -> None:
    raw = ("\r\n".join([*headers, "Subject: s", "", ""])).encode()
    assert header_importance(BytesParser().parsebytes(raw, headersonly=True)) == expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (["Importance: high"], 2),
        (["X-Priority: 5"], 0),
        (["Priority: urgent"], 2),
        ([], 1),
    ],
)
def test_i1_eas_serves_the_importance_the_mail_states(headers: list[str], expected: int) -> None:
    item = _item(*headers)
    assert importance_of(item) == expected
    assert ["Low", "Normal", "High"][importance_of(item)] == message_importance(item)


def test_i1_a_stated_value_beats_the_header() -> None:
    item = _item("Importance: high", props={"ews:msg:Importance": "Low"})
    assert importance_of(item) == 0
    normal = _item("Importance: high", props={"ews:msg:Importance": "Normal"})
    assert importance_of(normal) == 1


def test_i1_the_stored_long_beats_the_header() -> None:
    assert importance_of(_item("Importance: low", props={"tag:0x0017": "2"})) == 2


def test_i1_an_eas_draft_change_to_normal_overrides_a_high_header() -> None:
    item = _item("Importance: high")
    _store_importance(item, 1)
    assert importance_of(item) == 1
    _store_importance(item, 2)
    assert importance_of(item) == 2
    assert message_importance(item) == "High"


def test_i1_an_item_without_a_blob_is_normal() -> None:
    assert importance_of(Item(message_class="IPM.Note", subject="s")) == 1
