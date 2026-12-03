"""The child order of Microsoft's EWS item types, read from the vendored XSDs.

Tests use this as the independent statement of "XSD order": the production tables
(:data:`pyexchangeserver.ews.itemshape.SEQUENCES`) are compared against it, and response tests
sort the children they expect by it rather than by the code under test.
"""

from __future__ import annotations

import glob
from functools import cache
from pathlib import Path
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as SafeET

_XS = "{http://www.w3.org/2001/XMLSchema}"
_SCHEMAS = Path(__file__).parents[1] / "schemas" / "ews"


@cache
def _types() -> dict[str, Element]:
    types: dict[str, Element] = {}
    for path in sorted(glob.glob(str(_SCHEMAS / "*types*.xsd"))):
        for node in SafeET.parse(path).getroot().iter(f"{_XS}complexType"):
            name = node.get("name")
            if name:
                types.setdefault(name, node)
    return types


@cache
def xsd_sequence(type_name: str) -> tuple[str, ...]:
    """Every child element of the complex type, base type's first, in schema order."""
    node = _types()[type_name]
    names: list[str] = []
    content = node.find(f"{_XS}complexContent")
    if content is not None:
        extension = content.find(f"{_XS}extension")
        assert extension is not None
        names.extend(xsd_sequence((extension.get("base") or "").split(":")[-1]))
        sequence = extension.find(f"{_XS}sequence")
    else:
        sequence = node.find(f"{_XS}sequence")
    if sequence is not None:
        names.extend(child.get("name") or "" for child in sequence if child.tag == f"{_XS}element")
    return tuple(names)


def in_schema_order(type_name: str, names: set[str] | list[str]) -> list[str]:
    """``names`` sorted into the order the type's sequence puts them."""
    order = {name: index for index, name in enumerate(xsd_sequence(type_name))}
    return sorted(set(names), key=lambda name: order[name])
