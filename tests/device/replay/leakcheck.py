"""Tokens of a transcript, and the salted-hash list that proves none of them came from a capture.

Two readers share this module:

* the generator (``make_real_corpus.py``), which holds the raw capture and therefore the forbidden
  tokens themselves, and refuses to write a file in which any of them survives;
* ``test_real_corpus_leak.py``, which has only the hash list (kept outside the repository, named by
  ``PYX_FORBIDDEN_HASHES``) and checks the committed transcripts against it, so the guarantee
  outlives the raw capture.

Design (why hashes, why this tokenizer)
---------------------------------------
A *token* is a lower-cased run of letters/digits from any text a transcript carries (EAS WBXML
text and opaque data, EWS XML text and attributes, queries, headers, the metadata). Every
identifying string of the capture -- addresses, display names, subjects, body text, locations,
device ids, policy keys, server-minted guids -- is cut into tokens of three or more characters,
plus the whole address / identifier, and those are the forbidden set. A transcript passes when
none of its tokens is in the set.

The list holds ``pbkdf2_hmac(sha256, token, salt, 1000)`` of each forbidden token, not
the tokens: the test needs to recognise a leaked token, not to reproduce it. A guessable token
(a first name) can still be confirmed by someone who guesses it, which is why the list is only
hashes of what is *already absent* from the committed files and why the salt is per corpus; a
high-entropy token (a device id, a guid, a body word combination) cannot be recovered from it.
Words that are structural in the protocols (``Inbox``, ``IPM.Note``, XML names) are removed from
the forbidden set before hashing: they appear in the corpus legitimately, and they are not
personal data.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)

from pyexchangeserver.eas.wbxml import Element, WbxmlError, decode

ITERATIONS = 1000
MIN_LENGTH = 3
_RUN = re.compile(r"[A-Za-z0-9]+")
_WHOLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+%=/-]*[A-Za-z0-9]")


def tokens_of_text(text: str) -> set[str]:
    """Lower-cased tokens of one string: its alphanumeric runs and each whole address/identifier."""
    found = {run.lower() for run in _RUN.findall(text) if len(run) >= MIN_LENGTH}
    for whole in _WHOLE.findall(text):
        if len(whole) >= MIN_LENGTH and not whole.isalnum():
            found.add(whole.lower())
    return found


def hash_token(token: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", token.encode("utf-8"), salt, ITERATIONS).hex()[:32]


# --------------------------------------------------------------------------- #
# Every string a transcript line carries
# --------------------------------------------------------------------------- #


def _eas_strings(tree: Element) -> Iterator[str]:
    stack = [tree]
    while stack:
        element = stack.pop()
        if element.text:
            yield element.text
        if element.data:
            yield base64.b64encode(element.data).decode("ascii")
            yield element.data.decode("latin-1")
        stack.extend(element.children)


def _wbxml_strings(encoded: str) -> Iterator[str]:
    try:
        raw = base64.b64decode(encoded, validate=True)
        yield from _eas_strings(decode(raw))
    except (binascii.Error, WbxmlError, ValueError):
        yield encoded


def _xml_strings(text: str) -> Iterator[str]:
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(text.encode("utf-8"), parser)
    except etree.XMLSyntaxError:
        yield text
        return
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        if node.text and node.text.strip():
            yield node.text.strip()
        yield from node.attrib.values()


def _body_strings(body: dict[str, Any]) -> Iterator[str]:
    if body.get("wbxml_b64"):
        yield from _wbxml_strings(body["wbxml_b64"])
    if body.get("xml"):
        yield from _xml_strings(body["xml"])
    if body.get("text"):
        yield from _xml_strings(body["text"])


def _scalars(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _scalars(item)
    elif isinstance(value, list):
        for item in value:
            yield from _scalars(item)


def strings_of_record(record: dict[str, Any]) -> Iterator[str]:
    """Every string of one transcript line (a request/response record, fixture or metadata)."""
    for key, value in record.items():
        if key in ("request", "response") and isinstance(value, dict):
            yield from _body_strings(value)
        elif key == "query":
            yield str(value)
            yield from _query_strings(str(value))
        else:
            yield from _scalars(value)


def _query_strings(query: str) -> Iterator[str]:
    from pyexchangeserver.eas.query import EasQueryError, parse_query

    try:
        parsed = parse_query(query)
    except EasQueryError:
        return
    yield parsed.device_id
    yield parsed.device_type
    if parsed.policy_key is not None:
        yield str(parsed.policy_key)
    yield from parsed.params.values()


def tokens_of_lines(lines: Iterable[str]) -> set[str]:
    found: set[str] = set()
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for text in strings_of_record(json.loads(line)):
            found |= tokens_of_text(text)
    return found


def tokens_of_file(path: Path) -> set[str]:
    return tokens_of_lines(path.read_text("utf-8").splitlines())


def load_hashes(path: Path) -> tuple[bytes, set[str]]:
    data = json.loads(path.read_text("utf-8"))
    return bytes.fromhex(data["salt"]), set(data["hashes"])


def leaked(tokens: Iterable[str], salt: bytes, hashes: set[str]) -> list[str]:
    """The tokens whose hash is on the forbidden list (the tokens themselves are in the corpus)."""
    return sorted(token for token in tokens if hash_token(token, salt) in hashes)
