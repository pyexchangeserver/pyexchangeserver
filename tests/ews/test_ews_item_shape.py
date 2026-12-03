"""Unit tests for :func:`ews.operations.base.item_shape` — the BaseShape is never widened.

An ItemShape's BaseShape is what the client wrote: ``IdOnly`` + AdditionalProperties is not
upgraded to ``Default``; the AdditionalProperties are honored property by property instead
(m4c-01, [MS-OXWSCORE] 3.1.4.4; ``test_ews_item_shape_model.py`` / ``test_ews_item_properties.py``).
Before that, a FindItem carrying FieldURIs widened IdOnly to Default and ignored the list, which
is why these three tests used to expect ``Default``. A t:FieldURI that is only a m:SortOrder sort
key never counted.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element, fromstring

from pyexchangeserver.ews.operations.base import item_shape
from pyexchangeserver.ews.soap import NS_M, NS_T

_NS = f'xmlns:m="{NS_M}" xmlns:t="{NS_T}"'

_ITEM_SHAPE_IDONLY = "<t:BaseShape>IdOnly</t:BaseShape>"
_SORT_ORDER = (
    "<m:SortOrder>"
    '<t:FieldOrder Order="Descending"><t:FieldURI FieldURI="item:DateTimeReceived"/></t:FieldOrder>'
    "</m:SortOrder>"
)
_ADDITIONAL = (
    '<t:AdditionalProperties><t:FieldURI FieldURI="item:Subject"/></t:AdditionalProperties>'
)


def _find_item(inner: str) -> Element:
    return fromstring(f"<m:FindItem {_NS}>{inner}</m:FindItem>")


def _shape(inner: str) -> str:
    return item_shape(_find_item(inner))


def test_idonly_with_sort_order_stays_idonly() -> None:
    assert _shape(f"<m:ItemShape>{_ITEM_SHAPE_IDONLY}</m:ItemShape>{_SORT_ORDER}") == "IdOnly"


def test_idonly_with_additional_properties_stays_idonly() -> None:
    assert _shape(f"<m:ItemShape>{_ITEM_SHAPE_IDONLY}{_ADDITIONAL}</m:ItemShape>") == "IdOnly"


def test_idonly_with_both_sort_order_and_additional_stays_idonly() -> None:
    inner = f"<m:ItemShape>{_ITEM_SHAPE_IDONLY}{_ADDITIONAL}</m:ItemShape>{_SORT_ORDER}"
    assert _shape(inner) == "IdOnly"


def test_plain_idonly_unchanged() -> None:
    assert _shape(f"<m:ItemShape>{_ITEM_SHAPE_IDONLY}</m:ItemShape>") == "IdOnly"
