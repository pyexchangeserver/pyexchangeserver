"""Strict readers for text and numbers that arrive in a request and are stored or used as ids.

Two small rules, in one place so every app applies the same one:

* :func:`strip_xml_illegal`: a value the web stores can reach a Mac through EWS, which writes it
  into an XML 1.0 document. XML 1.0 has no spelling for most C0 control characters, a lone
  surrogate, U+FFFE or U+FFFF, so one such character typed or pasted in a name makes the whole
  response ill-formed (a list name with U+0001 loses the Mac's entire folder hierarchy). The web
  drops them where the value comes in. TAB, LF and CR are legal XML and stay, so a multi-line
  field (notes) keeps its lines.
* :func:`parse_uint` / :func:`parse_int`: ``str.isdigit()`` is true for ``"²"`` and
  ``int("²")`` raises, ``int("--5")`` raises, and ``int("9" * 5000)`` exceeds
  Python's integer-string limit; each of those used to be a ``500``. Only ASCII digits count, at
  most 18 of them (a 64-bit id fits), so a junk value is "not a number" and the caller says 404 or
  uses its default.
"""

from __future__ import annotations

import re

#: The characters XML 1.0 cannot carry: C0 controls except TAB, LF and CR, the surrogate range
#: (a lone surrogate is all a Python ``str`` can hold of it), U+FFFE and U+FFFF.
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_UINT = re.compile(r"[0-9]{1,18}")
_INT = re.compile(r"-?[0-9]{1,18}")


def strip_xml_illegal(text: str) -> str:
    """``text`` without the characters XML 1.0 cannot carry (TAB, LF and CR are kept)."""
    return _XML_ILLEGAL.sub("", text)


def parse_uint(text: object) -> int | None:
    """The non-negative integer ``text`` spells in ASCII digits (at most 18), else None."""
    if isinstance(text, str) and _UINT.fullmatch(text):
        return int(text)
    return None


def parse_int(text: object, default: int = 0) -> int:
    """The integer ``text`` spells (an optional ``-``, then at most 18 ASCII digits), else
    ``default``."""
    if isinstance(text, str) and _INT.fullmatch(text):
        return int(text)
    return default
