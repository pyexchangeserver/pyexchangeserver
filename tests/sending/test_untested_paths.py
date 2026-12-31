"""The send paths the copy map did not measure.

The gate on every send path of the copy map showed that the sends which compose and submit
inside the request's write transaction were not in it, and missed
the target of 3 x the message at 8 MiB of photos: EWS ReplyToItem and ForwardItem (3.2 to 3.3 x),
UpdateItem with a sending disposition (4.8 x), the web's Send of a reply or a forward of a large
message (4.0 x for a forward), and the Forwardees form of EAS SmartForward with a large comment
(21 x). What each held, and the fix:

* **ReplyToItem** read the References of the message it answers through the ORM
  (``compose.message_references`` -> ``_headers_of`` -> ``item.mime_blob``): the whole MIME of the
  source in Python (1.0 x) and in SQLite's memory, kept on the item, to read a few headers; and
  the UPDATE that marks the source answered (``replystate.record_verb``) found it alive, with the
  2.2 x that SQLite makes of the rebuilt row. A MIME that is large to the store is read as its
  header block alone now (``stored_head``: blob I/O, up to the first blank line).
* **ForwardItem** held the message it had composed (1.0 x) until the request ended, beside its
  stamped copy and the reading of the Sent copy, and so at the UPDATE. ``_dispose`` takes it out of
  the list it is handed, and nothing else holds it.
* **UpdateItem's sending dispositions** loaded the draft's MIME through the ORM after the edit
  had written it, held the composed MIME in the edit's own frame, checked it against its rows (a
  parse), read it (a parse) and read each copy (a parse each): 3 to 4 parses and 4 copies of the
  message at the peak. The edit lets go of the MIME it has written, and the send is SendItem's own
  (``read_draft_for_send`` or, for a draft the edit has just composed the MIME of,
  ``read_recomposed_draft``; ``prepare_draft``, ``store_prepared_draft``): the message is read
  once, the CRLF message is composed from the rows in one buffer and the stored MIME is not read.
* **The web's reply and forward** held the prepared message (the wire bytes and the decoded files of
  its reading) while the original was marked answered; the commit takes it out of the prepared send.
* **The Forwardees comment** (8 MiB of text) cost 21.1 x. 14.3 x of it is the reading of its Sent
  copy, the parse layer's (it does not read a text part lean), which this item does not change.
  The composition's own copies of the comment are let go of before the message is submitted, which
  makes it 18.2 x. It misses the target and has no gate (see the gates'
  docstring); it is a known limitation.
  (The comment is now capped at 1 MiB: ``test_forwardees_cap.py``.)

These tests pin, for each path that changed, the property its fix makes (each says whether it fails
on 080f1e0):

* the headers: a large stored message's References and importance are read without its MIME being
  loaded or held; the headers read from the header block are those the whole MIME gave, on the
  corpus of the scenarios and on random messages; a small message is loaded as it was;
* the memory: what Python holds when the source is marked answered (a reply, a forward, the web's),
  when a forward files its Sent copy, and when the Forwardees form submits its message; that no
  MIME is loaded through the ORM; the parses of every path of the gates' ``EXTRA_PATHS``;
* the draft an UpdateItem sends: ``read_recomposed_draft``, the composer's idempotence (why the
  message an edited draft is sent as is the one the code before the item sent), and, beside a
  verbatim copy of the old ``send_stored_item``, the same answers, rows and wire bytes on the
  drafts of the scenarios, edited or not, with and without a Sent copy;
* the web's commit takes the message out of the prepared send;
* what a client and a recipient see: the digests of ``one_reading_scenarios.MATRIX_219``, recorded
  on 080f1e0 (``git archive``, ``PYX_GOLDEN_DIR``) and asserted on the new code.

The peaks at 8 MiB of photos are gated in ``test_gates.py`` (``EXTRA_PATHS``), with the
makers this file uses. The code of 080f1e0 that this change replaces was held in a support module
until 2026-11-07: what it answered is now recorded as digests in this file.
Names the item adds are used where they are needed (never at import), so that each
test fails by itself on the code before it.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import random
import re
import tracemalloc
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch
from xml.sax.saxutils import quoteattr

import pytest
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session, sessionmaker

import one_reading_scenarios as sc
from pyexchangeserver import compose, outgoing
from pyexchangeserver.content.headeredit import crlf_endings
from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import sendmail
from pyexchangeserver.ews.access import build_access_context
from pyexchangeserver.ews.operations import createitem
from pyexchangeserver.ews.operations.base import EwsContext
from pyexchangeserver.ews.operations.sending import SendRefusedError, send_stored_item
from pyexchangeserver.ews.soap import build_request_envelope, parse_envelope
from pyexchangeserver.store import (
    Item,
    ItemTombstone,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_item,
    session_scope,
    update_item,
    user_by_address,
)
from pyexchangeserver.store.blobio import LARGE_BLOB_BYTES
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import drafts
from sending import test_last_paths as t18
from sending.test_gates import (
    EXTRA_PATHS,
    inbox_source,
    make_ews_response,
    make_ews_update_send,
    make_web_answer,
    peak_of_send,
    web_answer_draft,
)
from sending.test_gates import rig_for as rig_for  # noqa: F401
from sending.test_gates import rig_for_2_07 as rig_for_2_07  # noqa: F401
from sending.test_last_paths import alive_when_the_source_is_marked, stored_message
from sending.test_one_reading import (
    ALICE,
    BOB,
    CAROL,
    KIB,
    MIB,
    PASSWORD,
    SENDER,
    SIZES,
    Rig,
    Send,
    World,
    _eas_post,
    _eas_request,
    _ews_body,
    _ews_post,
    counted,
    ews_id,
    mailbox_of,
    photos_message,
    store,
)
from sending.test_one_reading import _cheap_passwords as _cheap_passwords  # noqa: F401
from sending.test_one_reading import world as world  # noqa: F401

big_body = pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")


#: What ``statements()`` records, among the SQL, when the accessor loads a message onto an item.
ACCESSOR_LOAD = "ACCESSOR LOAD item.mime_blob"


@contextmanager
def statements() -> Iterator[list[str]]:
    """The text of every SQL statement any engine executes while the block runs, and an
    :data:`ACCESSOR_LOAD` line wherever the accessor loads the message of an item onto it (the
    attribute's read: the row reads that put nothing on an instance are not that)."""
    from pyexchangeserver.store.accessor import MessageBytes

    seen: list[str] = []
    real_load = MessageBytes._load  # noqa: SLF001

    def before_execute(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        seen.append(statement)

    def load(self: MessageBytes, obj: object) -> bytes | None:
        if self.owner is Item:
            seen.append(ACCESSOR_LOAD)
        return real_load(self, obj)

    event.listen(Engine, "before_cursor_execute", before_execute)
    with patch.object(MessageBytes, "_load", load):
        try:
            yield seen
        finally:
            event.remove(Engine, "before_cursor_execute", before_execute)


def ormloads(seen: list[str]) -> list[str]:
    """What among ``seen`` loads an item's MIME onto the item (which holds the whole of it in
    Python, and reading it was a statement that held as much again in SQLite): the accessor's
    attribute read, and the ORM's own deferred load of the old column of a row of the previous
    release's form."""
    return [
        statement
        for statement in seen
        if statement == ACCESSOR_LOAD or "item.mime_blob AS item_mime_blob" in statement
    ]


# --------------------------------------------------------------------------- #
# What a client and a recipient see: the digests of the scenarios, recorded before the item
# --------------------------------------------------------------------------- #

#: ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting: each scenario's dump is written to
#: ``<dir>/<path>--<shape>.json`` and its digest appended to ``<dir>/golden.txt``. Run on the code
#: before the item (``git archive HEAD`` of the commit it is made on, 080f1e0), it is how
#: ``GOLDEN19`` below was made; run on any version, it gives the dumps to compare when a digest
#: differs.
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

#: (path, shape) -> the digest of the dump of the code before the item (080f1e0). The four of a
#: reply or a forward of the message with 8-bit headers were recorded again on 2026-12-31, when the
#: line above the quoted text began to say ``From: José <...>``, where it had said
#: ``From: =?utf-8?b?Sm9zw6k=?= <...>``. Those of the drafts that UpdateItem sends were recorded
#: again when a draft got the time it is sent for its Date: that field (and ``date_sent``, and the
#: blank line after the headers of a message that had none) is all that differs in the dumps.
GOLDEN19: dict[tuple[str, str], str] = {
    ("eas_forwardees", "a body of another type"): "e61871a6b3318b1cbb919caa",
    ("eas_forwardees", "a comment of 300 KiB"): "43af0e90172944c53d584689",
    ("eas_forwardees", "a comment of 300 KiB of plain ASCII"): "09d80feede82c503f4d5f959",
    ("eas_forwardees", "a comment of every kind of line break"): "1356d0e569e6b0dfea4caea1",
    ("eas_forwardees", "a comment of spaces"): "9b990c0e381a4e978243e9a3",
    ("eas_forwardees", "a comment with a line over 998 characters"): "918ca4a7d665d218e1bb25dd",
    (
        "eas_forwardees",
        "a comment with a line that starts like a boundary",
    ): "fbabc7bf6cffec6c3fd577aa",
    ("eas_forwardees", "a comment with accents"): "83c46790f174b781e78d71bb",
    ("eas_forwardees", "a comment with lines over 78 characters"): "5ba16ec16938954be9954f41",
    ("eas_forwardees", "a forwardee with a name"): "bb8b2dc9ca8671ab051d102a",
    ("eas_forwardees", "a request with a Mime"): "e54d5e27542b2808e6b4b4d2",
    ("eas_forwardees", "a retry of the same ClientId"): "f91dd4ec7f6ef14176538ee5",
    ("eas_forwardees", "a short comment"): "d5eb03619cc5350b8d19838b",
    ("eas_forwardees", "a source that is not a calendar item"): "12a23bfccf13a5fa69b2874d",
    ("eas_forwardees", "an HTML comment"): "6f6387cb34fab0a8bbd9d740",
    ("eas_forwardees", "an account that is not the primary one"): "8e92d6e36346c3ddea4272c3",
    ("eas_forwardees", "no comment"): "9b990c0e381a4e978243e9a3",
    ("eas_forwardees", "two forwardees"): "86c1a5257e5d0dedb09823cc",
    ("ews_forward_local_saved", "a header block of 65537 bytes"): "fa7130f3c92c262f720659b6",
    ("ews_forward_local_saved", "a note with References, folded"): "2508f9ff10374fd11b98987e",
    ("ews_forward_local_saved", "a plain note"): "af312c428a2d08b5b694c649",
    ("ews_forward_local_saved", "html with inline images"): "bbab7e15cb0f794a2175ba2a",
    ("ews_forward_local_saved", "nine large photos with References"): "897c607d881f156f5792fde9",
    ("ews_forward_saved", "8-bit headers"): "767af9d3fcd8550894e0e7bc",
    ("ews_forward_saved", "a calendar request"): "c568295262ecb9216ca171d3",
    ("ews_forward_saved", "a header block of 140000 bytes"): "2da4e9967c3961c5b71fe4b2",
    ("ews_forward_saved", "a header block of 65536 bytes"): "14d9fd85c886ab18aa7f30c2",
    ("ews_forward_saved", "a header block of 65537 bytes"): "ac86602c542f91fd84ed99ca",
    ("ews_forward_saved", "a header block of 65539 bytes"): "a5886c1e1bcbe58d1493b199",
    ("ews_forward_saved", "a note whose References a client set"): "6399770643aacfb9699796cc",
    ("ews_forward_saved", "a note with References and no In-Reply-To"): "d937d5ed689b1eb16a6a0479",
    ("ews_forward_saved", "a note with References on one line"): "c25d8f79762e8f661d7a6dbb",
    ("ews_forward_saved", "a note with References, folded"): "5ef1693fb73b610c3b987e7d",
    ("ews_forward_saved", "a note with no Message-ID"): "9fd4b1e993d0d890d7d09f0d",
    ("ews_forward_saved", "a plain note"): "8de78f648789cf6a7d24f0c0",
    ("ews_forward_saved", "a winmail.dat"): "8d982bb9abfb2b8f90c4f9c9",
    ("ews_forward_saved", "a word that decodes to a line break"): "c8fd0987215d9205875da8ec",
    ("ews_forward_saved", "bare LF line ends"): "d2e5957c7beaf89cbc96ebbe",
    ("ews_forward_saved", "html with inline images"): "c45ed8183339e3a58f2011f0",
    ("ews_forward_saved", "lone CR line ends"): "d2e5957c7beaf89cbc96ebbe",
    ("ews_forward_saved", "long folded headers"): "03cb73dd354bbf797a32f9b0",
    ("ews_forward_saved", "nine large photos"): "2caf1146a96219dce15a4786",
    ("ews_forward_saved", "nine large photos with References"): "98fafbefa2e7262d9a5f95cd",
    ("ews_forward_saved", "nine small photos"): "884c0645a9470761dfa8845c",
    ("ews_forward_saveonly", "a header block of 65537 bytes"): "abea8c901f891287c44bc97c",
    ("ews_forward_saveonly", "a note with References, folded"): "f79b7f84d3a17aeece44342d",
    ("ews_forward_saveonly", "a plain note"): "95b7e2c8e5a1d9bde81cc0a1",
    ("ews_forward_saveonly", "html with inline images"): "2fe629da49f09ff1368bc9b4",
    ("ews_forward_saveonly", "nine large photos with References"): "733cffd6c9e87718a1c30db0",
    ("ews_forward_sendonly", "8-bit headers"): "59c75ce7d2738b78e52dbfcc",
    ("ews_forward_sendonly", "a calendar request"): "0553f47033ad56ed674c0fde",
    ("ews_forward_sendonly", "a header block of 140000 bytes"): "7e37c6e8c74a62210401b854",
    ("ews_forward_sendonly", "a header block of 65536 bytes"): "78623061851f8acfcdaad408",
    ("ews_forward_sendonly", "a header block of 65537 bytes"): "aa3cfdfc6f10c17a45ebd3b3",
    ("ews_forward_sendonly", "a header block of 65539 bytes"): "581a75d9d0a50c0044d975ef",
    ("ews_forward_sendonly", "a note whose References a client set"): "366d062c44032368b6234535",
    (
        "ews_forward_sendonly",
        "a note with References and no In-Reply-To",
    ): "b9a2765db640d807c9e4bc51",
    ("ews_forward_sendonly", "a note with References on one line"): "9917fad88382d3a80328a3e6",
    ("ews_forward_sendonly", "a note with References, folded"): "4177b1f46e185dc830718c70",
    ("ews_forward_sendonly", "a note with no Message-ID"): "590bb62d8e963dc827694ebf",
    ("ews_forward_sendonly", "a plain note"): "5fd4e9cfb76fe99a29805d84",
    ("ews_forward_sendonly", "a winmail.dat"): "6c0c265fab70263037c478a8",
    ("ews_forward_sendonly", "a word that decodes to a line break"): "3af103f80c02b5e3c2c26bf8",
    ("ews_forward_sendonly", "bare LF line ends"): "0de4a9e56a3d3e08ec24fa70",
    ("ews_forward_sendonly", "html with inline images"): "c3a923dadb8e5566d73aae14",
    ("ews_forward_sendonly", "lone CR line ends"): "0de4a9e56a3d3e08ec24fa70",
    ("ews_forward_sendonly", "long folded headers"): "7477cefb337bc695a0702c49",
    ("ews_forward_sendonly", "nine large photos"): "3c8617e6deaaa27ac84c6014",
    ("ews_forward_sendonly", "nine large photos with References"): "33188023f6799b25f62f6a0d",
    ("ews_forward_sendonly", "nine small photos"): "9d1408c3451fdaa98062d722",
    ("ews_reply_saved", "8-bit headers"): "df684f3d5ffa28ca1e7163e4",
    ("ews_reply_saved", "a calendar request"): "fd9cb184e1f4ebcb8cb2a4a1",
    ("ews_reply_saved", "a header block of 140000 bytes"): "02543672b83d7ca079e0ae16",
    ("ews_reply_saved", "a header block of 65536 bytes"): "1fb33889c9069c7cb4fd1acb",
    ("ews_reply_saved", "a header block of 65537 bytes"): "e77e68904530f6ece33ced98",
    ("ews_reply_saved", "a header block of 65539 bytes"): "6f566f513f4feacd02474257",
    ("ews_reply_saved", "a note whose References a client set"): "c8015827d8593baab7c7aa7b",
    ("ews_reply_saved", "a note with References and no In-Reply-To"): "07c3e404701120f5e1a4f59a",
    ("ews_reply_saved", "a note with References on one line"): "e5de2aca3dc43d3c01ad0861",
    ("ews_reply_saved", "a note with References, folded"): "ab4d0e6167da4a52524aa9c8",
    ("ews_reply_saved", "a note with no Message-ID"): "f2eeeb37d01aaf7dd4edd3d5",
    ("ews_reply_saved", "a plain note"): "62b909daa8d17b0087d9dca3",
    ("ews_reply_saved", "a winmail.dat"): "b1caf8bb257b24eb7d21d09f",
    ("ews_reply_saved", "a word that decodes to a line break"): "6b036296539620d46111c4ea",
    ("ews_reply_saved", "bare LF line ends"): "368194bc80db31975c979ed1",
    ("ews_reply_saved", "html with inline images"): "6793e3172712862d780bfb00",
    ("ews_reply_saved", "lone CR line ends"): "368194bc80db31975c979ed1",
    ("ews_reply_saved", "long folded headers"): "fb783c00c4185b65878ffefc",
    ("ews_reply_saved", "nine large photos"): "9da5d6a506d40bde5469f466",
    ("ews_reply_saved", "nine large photos with References"): "0ac8152b45070f1d2bd3f66e",
    ("ews_reply_saved", "nine small photos"): "6897a6b049329d7019276aca",
    ("ews_reply_saved_alias", "a header block of 65537 bytes"): "7226533446fe4119e4a0c55c",
    ("ews_reply_saved_alias", "a note with References, folded"): "edc54a93a60ec7443f72ed99",
    ("ews_reply_saved_alias", "a plain note"): "552902c90dd203b2303991b4",
    ("ews_reply_saved_alias", "html with inline images"): "37f88b3b6c2ec5c33c60938e",
    ("ews_reply_saved_alias", "nine large photos with References"): "15811ea9028bd1571ebd3617",
    ("ews_reply_saveonly", "a header block of 65537 bytes"): "4b6f1e9afc315104d2455133",
    ("ews_reply_saveonly", "a note with References, folded"): "4b5203290f5ffb50f3f8476f",
    ("ews_reply_saveonly", "a plain note"): "d6dfd5f55ce3f3fe2b4612b4",
    ("ews_reply_saveonly", "html with inline images"): "999e32e5ef863c76cc69ac00",
    ("ews_reply_saveonly", "nine large photos with References"): "e03be28aebd86ddafb5f3369",
    ("ews_reply_sendonly", "8-bit headers"): "26a33653623365540bb8bde7",
    ("ews_reply_sendonly", "a calendar request"): "3731e74c97d91308a1cb848e",
    ("ews_reply_sendonly", "a header block of 140000 bytes"): "4d6fea06430fc735f54f5342",
    ("ews_reply_sendonly", "a header block of 65536 bytes"): "daad62d090e628b0e8b57c22",
    ("ews_reply_sendonly", "a header block of 65537 bytes"): "d0a290afcf2db1680a2f1d6f",
    ("ews_reply_sendonly", "a header block of 65539 bytes"): "df8f4d084731cfcfe7622b66",
    ("ews_reply_sendonly", "a note whose References a client set"): "0f2217acb0410d8fd74d20ee",
    ("ews_reply_sendonly", "a note with References and no In-Reply-To"): "064253eb55ea68d6a01d4cba",
    ("ews_reply_sendonly", "a note with References on one line"): "6e83d0fb64a7ccd1d0983b40",
    ("ews_reply_sendonly", "a note with References, folded"): "50578bfdd8eb58fb9aa3f433",
    ("ews_reply_sendonly", "a note with no Message-ID"): "22651ff411e899fc79e904bb",
    ("ews_reply_sendonly", "a plain note"): "5aad0eff9e78513bcc168c22",
    ("ews_reply_sendonly", "a winmail.dat"): "20d5a6286cc47709652dfa5b",
    ("ews_reply_sendonly", "a word that decodes to a line break"): "bc5d943b74205ad8ba07e7c5",
    ("ews_reply_sendonly", "bare LF line ends"): "c40e7c3c7f3f30dc3f6a45b1",
    ("ews_reply_sendonly", "html with inline images"): "c820b04c9c5de86c5603c477",
    ("ews_reply_sendonly", "lone CR line ends"): "c40e7c3c7f3f30dc3f6a45b1",
    ("ews_reply_sendonly", "long folded headers"): "3d3926637e2907ad85f07c78",
    ("ews_reply_sendonly", "nine large photos"): "e5e0d482a7cbcb254a2c801e",
    ("ews_reply_sendonly", "nine large photos with References"): "8001210bf8ea1bf1ad167df8",
    ("ews_reply_sendonly", "nine small photos"): "d97853c9ba5a60923d1feb7c",
    ("ews_replyall_saved", "a header block of 65537 bytes"): "993c8e2bc4e15b01e9257679",
    ("ews_replyall_saved", "a note with References, folded"): "4e83c5db13b2d96797d4c926",
    ("ews_replyall_saved", "a plain note"): "3b8700ee0230270e88f25da1",
    ("ews_replyall_saved", "html with inline images"): "05032855a2f4554ae3284372",
    ("ews_replyall_saved", "nine large photos with References"): "3a42c76f8f0d1ae1a78fac04",
    ("ews_update_saved", "8-bit headers / subject"): "9f29818486af6540e557f32f",
    ("ews_update_saved", "From someone else / flag"): "55e1311b1a4b691ce476738c",
    ("ews_update_saved", "From someone else / subject"): "3bcff11ad311cfd8ea71101e",
    ("ews_update_saved", "a calendar request / flag"): "a677959e5e8340983e557bf8",
    ("ews_update_saved", "a calendar request / subject"): "5dcc3e9407c1b2a426ffaf75",
    ("ews_update_saved", "a header block over the limit / subject"): "8540f42f767e42f41aafb30e",
    ("ews_update_saved", "a note with a Bcc header / body"): "75edec2739ce745458501201",
    ("ews_update_saved", "a note with a Bcc header / flag"): "1a46e6a100dbd7704fada2b9",
    ("ews_update_saved", "a note with a Bcc header / subject"): "b9ba7b2fcf8e13f82a0345da",
    (
        "ews_update_saved",
        "a note with a Bcc header and a Bcc row / bcc",
    ): "382df711cfd42c5d58687e2e",
    (
        "ews_update_saved",
        "a note with a Bcc header and a Bcc row / flag",
    ): "9d75061c36c10ee21d8da4f5",
    (
        "ews_update_saved",
        "a note with a Bcc header and a Bcc row / subject",
    ): "536ef7938294b0e4b4e5cdd6",
    ("ews_update_saved", "a note with no Date or Message-ID / subject"): "5646a807db28d73c07c51e74",
    ("ews_update_saved", "a plain note / bcc"): "382df711cfd42c5d58687e2e",
    ("ews_update_saved", "a plain note / body"): "75edec2739ce745458501201",
    ("ews_update_saved", "a plain note / flag"): "4442c51eb654ac2d8f69f2a7",
    ("ews_update_saved", "a plain note / subject"): "b9ba7b2fcf8e13f82a0345da",
    ("ews_update_saved", "a plain note / subject, saved in Drafts"): "0b096538e90c1d4bbc76d035",
    (
        "ews_update_saved",
        "a plain note / subject, saved in a missing folder",
    ): "c0e361c57e0053db611177f6",
    ("ews_update_saved", "a signed message / flag"): "8a34974a07d44153ec90bbf9",
    ("ews_update_saved", "a signed message / subject"): "8a34974a07d44153ec90bbf9",
    ("ews_update_saved", "a winmail.dat / subject"): "7480c6b170f7023b55aeb330",
    (
        "ews_update_saved",
        "a word that decodes to a line break / subject",
    ): "bc320351c7a82516e8eabd2e",
    ("ews_update_saved", "an alias From and Bcc rows / bcc"): "7e9cf597e5f7aa0767a2255e",
    ("ews_update_saved", "an alias From and Bcc rows / body"): "7a3fc3b128dac806f41cb37a",
    ("ews_update_saved", "an alias From and Bcc rows / subject"): "c289fb28d651918523762042",
    ("ews_update_saved", "an alias From and a large message / subject"): "f7c65a50ab393c03d3508601",
    ("ews_update_saved", "bare LF line ends / flag"): "8c925181245eec951d74e280",
    ("ews_update_saved", "bare LF line ends / subject"): "35b032ba4923ee196867c957",
    ("ews_update_saved", "html with inline images / subject"): "37a861004f7f09b37da7c013",
    ("ews_update_saved", "lone CR line ends / subject"): "dda8ce1a411809e008e9d5f6",
    ("ews_update_saved", "long folded headers / subject"): "8751a90020eb0be1c2bd1dc0",
    ("ews_update_saved", "nine large photos with a Bcc header / body"): "a41bf24ac3c7fdaa31128730",
    ("ews_update_saved", "nine large photos with a Bcc header / flag"): "e37cf907f607521d2c8b60f5",
    (
        "ews_update_saved",
        "nine large photos with a Bcc header / subject",
    ): "d7b4d9a349b0d694fd91fdb2",
    (
        "ews_update_saved",
        "nine large photos with a Bcc header / subject, saved in Drafts",
    ): "fd9c079a1af318aa87fc32df",
    ("ews_update_saved", "nine large photos with a Bcc row / subject"): "17dc9d97013c53b38d9d274e",
    (
        "ews_update_saved",
        "nine large photos, no Date or Message-ID / subject",
    ): "44f779a13945b66003eeb2dd",
    ("ews_update_saved", "nine small photos with a Bcc header / bcc"): "7c1c2a054ea912be4901d1dd",
    (
        "ews_update_saved",
        "nine small photos with a Bcc header / subject",
    ): "f35ffb8b6afe74d7113c3a9a",
    ("ews_update_saved", "nobody to send to / subject"): "347599d776eaf82e9368ef94",
    ("ews_update_saved", "three photos of 0 bytes / subject"): "0acdb58296b5162460f34e10",
    ("ews_update_saved", "three photos of 1 bytes / subject"): "fd34399b6f3404de6ce1c236",
    ("ews_update_saved", "three photos of 1824 bytes / subject"): "5850559c4dd5f1611e343719",
    ("ews_update_saved", "three photos of 56 bytes / subject"): "d219114f63d66baf70c74e3b",
    ("ews_update_saved", "three photos of 57 bytes / subject"): "204bf28b53d1983a005748ef",
    ("ews_update_saved", "three photos of 58 bytes / subject"): "7fb729102b23749148397114",
    ("ews_update_saved", "three photos of 58368 bytes / subject"): "d4e9db1dc08c727fe7bccbdd",
    ("ews_update_saved", "three photos of 58369 bytes / subject"): "c744f4ef1e924d03888474ee",
    ("ews_update_sendonly", "8-bit headers / subject"): "3dd14ed0f2ba36bc0bf6f358",
    ("ews_update_sendonly", "From someone else / flag"): "55e1311b1a4b691ce476738c",
    ("ews_update_sendonly", "From someone else / subject"): "3bcff11ad311cfd8ea71101e",
    ("ews_update_sendonly", "a calendar request / flag"): "96f06f5efbeedd4a6e1ba287",
    ("ews_update_sendonly", "a calendar request / subject"): "5055c24bc0f0b16f26cf780f",
    ("ews_update_sendonly", "a header block over the limit / subject"): "a516141388f66ca25cf79e8d",
    ("ews_update_sendonly", "a note with a Bcc header / body"): "b3543d8c3d19444b35deb872",
    ("ews_update_sendonly", "a note with a Bcc header / flag"): "5c00387c7a712b39f24743fa",
    ("ews_update_sendonly", "a note with a Bcc header / subject"): "6bf81f45257961555343e023",
    (
        "ews_update_sendonly",
        "a note with a Bcc header and a Bcc row / bcc",
    ): "8deaac5e600809d2fff818ac",
    (
        "ews_update_sendonly",
        "a note with a Bcc header and a Bcc row / flag",
    ): "328e595bde54c4ebd9ba87e3",
    (
        "ews_update_sendonly",
        "a note with a Bcc header and a Bcc row / subject",
    ): "f08e55b1f24f4115924f08cc",
    (
        "ews_update_sendonly",
        "a note with no Date or Message-ID / subject",
    ): "35f9235f40e9cd814d48c02d",
    ("ews_update_sendonly", "a plain note / bcc"): "8deaac5e600809d2fff818ac",
    ("ews_update_sendonly", "a plain note / body"): "b3543d8c3d19444b35deb872",
    ("ews_update_sendonly", "a plain note / flag"): "6e3c1889605531f5044dfb75",
    ("ews_update_sendonly", "a plain note / subject"): "6bf81f45257961555343e023",
    ("ews_update_sendonly", "a plain note / subject, saved in Drafts"): "6bf81f45257961555343e023",
    (
        "ews_update_sendonly",
        "a plain note / subject, saved in a missing folder",
    ): "6bf81f45257961555343e023",
    ("ews_update_sendonly", "a signed message / flag"): "534447ca17e1612a08a5cdc1",
    ("ews_update_sendonly", "a signed message / subject"): "534447ca17e1612a08a5cdc1",
    ("ews_update_sendonly", "a winmail.dat / subject"): "3aa656aa57ba846e78c5043b",
    (
        "ews_update_sendonly",
        "a word that decodes to a line break / subject",
    ): "2e981f125f2e040f95ccb087",
    ("ews_update_sendonly", "an alias From and Bcc rows / bcc"): "a9f61b3fd20d018a7fe9043c",
    ("ews_update_sendonly", "an alias From and Bcc rows / body"): "e1c34bf215058505cc2b517a",
    ("ews_update_sendonly", "an alias From and Bcc rows / subject"): "34dd094d43d5b06d2057768f",
    (
        "ews_update_sendonly",
        "an alias From and a large message / subject",
    ): "0a8ba689977180a378fcccaa",
    ("ews_update_sendonly", "bare LF line ends / flag"): "73ca0b5e0e5885fc48dc0c0b",
    ("ews_update_sendonly", "bare LF line ends / subject"): "083dbe97a777c26cdc52e579",
    ("ews_update_sendonly", "html with inline images / subject"): "0ecad2e3218f832d8ad7a13b",
    ("ews_update_sendonly", "lone CR line ends / subject"): "f47f7359e0d83d90f75b6bdf",
    ("ews_update_sendonly", "long folded headers / subject"): "0639a01b900878dfbe89767d",
    (
        "ews_update_sendonly",
        "nine large photos with a Bcc header / body",
    ): "5066ed79ce92c4af649688cb",
    (
        "ews_update_sendonly",
        "nine large photos with a Bcc header / flag",
    ): "c97fbeb945e5483e44f364c5",
    (
        "ews_update_sendonly",
        "nine large photos with a Bcc header / subject",
    ): "6e51dc0b2cda68a75952ecdd",
    (
        "ews_update_sendonly",
        "nine large photos with a Bcc header / subject, saved in Drafts",
    ): "6e51dc0b2cda68a75952ecdd",
    (
        "ews_update_sendonly",
        "nine large photos with a Bcc row / subject",
    ): "87c1ed745c93c864e69d992f",
    (
        "ews_update_sendonly",
        "nine large photos, no Date or Message-ID / subject",
    ): "ef0b729b806c70018a33221e",
    (
        "ews_update_sendonly",
        "nine small photos with a Bcc header / bcc",
    ): "b0474eb662a507420276aee1",
    (
        "ews_update_sendonly",
        "nine small photos with a Bcc header / subject",
    ): "49d85d4717c1ee31352530d7",
    ("ews_update_sendonly", "nobody to send to / subject"): "347599d776eaf82e9368ef94",
    ("ews_update_sendonly", "three photos of 0 bytes / subject"): "0232b864babaa0e39c1f192d",
    ("ews_update_sendonly", "three photos of 1 bytes / subject"): "3d19fc923ec022b340f32bbc",
    ("ews_update_sendonly", "three photos of 1824 bytes / subject"): "a2ce6ed26a6da3e87c6d0407",
    ("ews_update_sendonly", "three photos of 56 bytes / subject"): "25afa1c59f46a66b43a300d3",
    ("ews_update_sendonly", "three photos of 57 bytes / subject"): "91fe650fe4873dc39339a564",
    ("ews_update_sendonly", "three photos of 58 bytes / subject"): "0aff8c2e9d62766efa1ad29a",
    ("ews_update_sendonly", "three photos of 58368 bytes / subject"): "3c5835aa59466cd040336841",
    ("ews_update_sendonly", "three photos of 58369 bytes / subject"): "ec44122a8868c26f50b5d2d6",
    ("web_forward", "a header block of 65537 bytes"): "9082737687c4691a4ebfb9e0",
    ("web_forward", "a note whose References a client set"): "ce47468e79cc7d162a895b93",
    ("web_forward", "a note with References, folded"): "80ccd4cc7c2d80961e39ccd6",
    ("web_forward", "a plain note"): "67a7d827fe5d97d12a0e5844",
    ("web_forward", "html with inline images"): "69d962c403db5aaf3c723bb1",
    ("web_forward", "nine large photos"): "1913ea822fe817e5c2ebd522",
    ("web_forward", "nine large photos with References"): "190aef3492806fa5921e8bf0",
    ("web_forward", "nine small photos"): "621f00cc2c7d74bffe0f9a86",
    ("web_reply", "a header block of 65537 bytes"): "ea90741ff085c27213fe59f4",
    ("web_reply", "a note whose References a client set"): "6af6179bde83b7f7ff83b75e",
    ("web_reply", "a note with References, folded"): "23d57f08327e2f8e09683718",
    ("web_reply", "a plain note"): "f21d6bf79dfc050e768bce08",
    ("web_reply", "html with inline images"): "cc07a3514ebb1025363d4cc2",
    ("web_reply", "nine large photos"): "f9a8ca29853502f6949de5c9",
    ("web_reply", "nine large photos with References"): "afc295dbb207ea9edbcb4446",
    ("web_reply", "nine small photos"): "df084d0693e47daef74e6e64",
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


@pytest.mark.parametrize(
    ("path", "shape"), sc.CASES_219, ids=[f"{p}: {s}" for p, s in sc.CASES_219]
)
@big_body
async def test_what_is_stored_and_sent_is_what_the_code_before_stored_and_sent(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every path of the item on its shapes (``one_reading_scenarios.MATRIX_219``): the wire
    message and the queue, the rows of every copy (item, recipients, attachments, properties), the
    answer the client got and the refusals logged, digested. The digests are those of the code
    before the item. (Passes on 080f1e0, where they were recorded: it is the code after that is
    held to them, and it fails on the first byte, row or answer that differs.)"""
    result = await sc.run_case_219(path, shape, tmp_path, monkeypatch)
    digest = sc.digest(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(path)}--{_slug(shape)}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden.txt", "a", encoding="utf-8") as table:
            table.write(f"{path}|{shape}|{digest}\n")
        return
    assert GOLDEN19, "the digests of the code before the item have not been recorded"
    assert digest == GOLDEN19[(path, shape)], f"{path} / {shape}: {digest}"


def test_every_scenario_has_its_digest_and_every_digest_its_scenario() -> None:
    """A shape added to the scenarios without being recorded on the code before the item fails
    here, and so does a digest whose scenario is gone. (Passes on 080f1e0: the table is complete
    there too.)"""
    assert set(GOLDEN19) == set(sc.CASES_219)


# --------------------------------------------------------------------------- #
# What a message's headers are read as: its header block, and no more (EWS ReplyToItem)
# --------------------------------------------------------------------------- #


def threaded_message(size: int) -> bytes:
    """A message of about ``size`` bytes (nine photos) with the headers that are read of a stored
    MIME: the threading headers, the importance and the sensitivity."""
    return sc.with_envelope(
        sc.photos(count=9, each=size * 8 // 100, seed=3),
        to=ALICE,
        sender=SENDER,
        extra=(
            "References: <p1@remote.example>\r\n <p2@remote.example>",
            "In-Reply-To: <p2@remote.example>",
            "Importance: high",
            "Sensitivity: Private",
        ),
    )


def inbox_item(world: World, raw: bytes) -> int:
    """The id of an item in Alice's Inbox that holds ``raw`` as its MIME, made with no reading of
    it (the item's columns are not what the tests ask about)."""
    with session_scope(world.factory) as session:
        inbox = folder_by_role(session, mailbox_of(session, ALICE).id, SpecialFolder.INBOX)
        assert inbox is not None
        return create_item(session, folder=inbox, subject="x", size=len(raw), mime_blob=raw).id


@pytest.mark.parametrize("reader", ["message_references", "message_importance", "_headers_of"])
def test_the_headers_of_a_large_stored_message_are_read_from_its_header_block_alone(
    world: World, reader: str
) -> None:
    """A message of 8 MiB is in the database, and its References (or its importance, or its header
    block) are read: the answer is right, and the MIME is not loaded onto the item (not held by it
    still) nor held in memory at any moment (at most 0.1 x the message at the peak: the pieces the
    block is read in, 0.03 x). Through the ORM the whole of it was: a reply to a message of 8 MiB
    held 8.2 MiB when the message was marked answered. (Fails on 080f1e0: the MIME is loaded,
    1.0 x.)"""
    raw = threaded_message(8 * MIB)
    item_id = inbox_item(world, raw)
    read = getattr(compose, reader)
    with session_scope(world.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        assert not Item.mime_blob.held(item)
        gc.collect()
        tracemalloc.start(1)
        try:
            base = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            answer = read(item)
            peak = tracemalloc.get_traced_memory()[1] - base
        finally:
            tracemalloc.stop()
        assert not Item.mime_blob.held(item), "the MIME was loaded onto the item"
        assert peak <= 0.1 * len(raw), f"{peak / len(raw):.2f} x the message at the peak"
    if reader == "message_references":
        assert answer == "<p1@remote.example> <p2@remote.example>"
    elif reader == "message_importance":
        assert answer == "High"
    else:
        assert answer["References"] is not None and answer["In-Reply-To"] == "<p2@remote.example>"


def test_a_small_message_is_loaded_as_it_was(world: World) -> None:
    """Below the size from which a message is read with blob I/O the ORM's load is the one
    statement that every reader of the item shares, and stays where it is: the MIME is loaded onto
    the item by the first reader, and the others find it there, as they always did, so nothing
    changes for the many small messages a listing reads the importance of. (Passes on 080f1e0:
    nothing changed.)"""
    item_id = inbox_item(world, threaded_message(100 * KIB))
    with session_scope(world.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        assert not Item.mime_blob.held(item)
        with statements() as seen:
            assert compose.message_references(item) == "<p1@remote.example> <p2@remote.example>"
            assert compose.message_importance(item) == "High"
            assert compose.message_sensitivity(item) == "Private"
        assert Item.mime_blob.held(item)
        assert len(ormloads(seen)) == 1, seen
    assert compose._headers_of(Item(size=0, mime_blob=None)) is None  # noqa: SLF001


def padding(size: int, eol: bytes = b"\r\n") -> bytes:
    """Lines of text, none of them blank, ``size`` bytes in all (a body that has no blank line to
    stop a read of the header block at)."""
    return (b"p" * 77 + eol) * (size // 79)


def random_message(rng: random.Random, *, large: bool) -> bytes:
    """A message with a header block of fields in a random order (some twice, some folded, some
    empty, some with accents, raw or as encoded words), a random line end (CRLF, LF, a lone CR or a
    mix of them), a blank line that ends the block or none, and a body."""
    names = [
        *("From", "To", "Cc", "Subject", "References", "In-Reply-To", "Importance", "X-Priority"),
        *("Priority", "X-MSMail-Priority", "Sensitivity", "Message-ID", "Date", "X-Custom"),
        *("References", "Importance"),  # (twice: two of the same field)
    ]
    values = [
        "<a@x.example>",
        "<a@x.example> <b@x.example>",
        "high",
        "Low",
        "1 (Highest)",
        "5 (Lowest)",
        "urgent",
        "Private",
        "Company-Confidential",
        "caf\xe9 ☃",
        "=?utf-8?q?caf=C3=A9?=",
        "x" * 300,
        "",
        " ",
        "a, b <c@x.example>",
    ]
    style = rng.choice(["crlf", "lf", "cr", "mixed"])

    def eol() -> bytes:
        return {"crlf": b"\r\n", "lf": b"\n", "cr": b"\r"}.get(style) or rng.choice(
            [b"\r\n", b"\n", b"\r"]
        )

    block = b""
    for _ in range(rng.randint(1, 12)):
        name = rng.choice(names)
        line = f"{name}: {rng.choice(values)}".encode("utf-8", "surrogateescape")
        for _ in range(rng.choice([0, 0, 1, 2])):
            line += eol() + b" " + rng.choice(values).encode()
        block += line + eol()
    ended = rng.choice([True, True, True, False])
    body = padding(rng.choice([300_000, 400_000]) if large else rng.choice([0, 80, 5_000]), eol())
    return block + (eol() if ended else b"") + body


def header_corpus() -> dict[str, bytes]:
    """Messages to read the headers of: the shapes of the scenarios, as they are and padded to a
    size that is read with blob I/O (a body with no blank line in it), and random ones."""
    corpus: dict[str, bytes] = {}
    for name, build in {**sc.SHAPES, **sc.SOURCES_219}.items():
        raw = build()
        corpus[name] = raw
        corpus[f"{name}, padded"] = (
            raw + (b"\r" if b"\r\n" not in raw else b"\r\n") + padding(300_000)
        )
    rng = random.Random(2019)
    for n in range(60):
        corpus[f"random {n}"] = random_message(rng, large=False)
        corpus[f"random {n}, large"] = random_message(rng, large=True)
    return corpus


#: The digest of what ``read_headers`` answers for every message of ``header_corpus``, in order:
#: what the code before the change (080f1e0: the whole MIME parsed for the headers, copied verbatim
#: in a support module until 2026-11-07) answered, recorded from the new reader
#: (equal to it, item by item, in the run that last held them to each other), boundaries made one.
#: Recorded again on 2026-12-31 for 16 random messages of the 184: their Message-ID is read to its
#: end (it was ``<a@x.example> `` of ``<a@x.example> <b@x.example>``), and the blanks behind a
#: Message-ID or a References are no part of it. Every other field of every message is the same.
GOLDEN_HEADERS = "f06406ae212d9afe8f9b7e80"


def _digest(value: object) -> str:
    return hashlib.sha256(repr(value).encode("utf-8", "surrogatepass")).hexdigest()[:24]


def read_headers(item: Item) -> tuple[object, ...]:
    """What is read of an item's headers by the readers of ``compose``: its header fields, as names
    and values, and the three answers built on them."""
    headers = compose._headers_of(item)  # noqa: SLF001
    answers = (
        compose.message_references(item),
        compose.message_importance(item),
        compose.message_sensitivity(item),
    )
    try:
        fields = (
            None if headers is None else [(name, str(value)) for name, value in headers.items()]
        )
    except Exception as exc:  # noqa: BLE001 - what a header the parser cannot read gives is compared too
        fields = ("error", type(exc).__name__)
    return fields, *answers


def test_the_headers_read_from_the_header_block_are_those_read_from_the_whole_message(
    world: World,
) -> None:
    r"""The headers of a stored message read from its header block (with blob I/O when it is large,
    from what the item holds when it is small) are the headers the whole MIME gave, field by field
    and value by value, and so are the References, the importance and the sensitivity built on
    them (the whole-MIME reading was retired 2026-11-07: the answers are held to a digest
    recorded from it, ``GOLDEN_HEADERS``): on every shape of the scenarios' corpus (messages of
    every line end, folded and 8-bit headers, a block of 140 000 bytes), each as it is and padded
    to blob I/O's size, and on 120 random messages (fields twice and folded and empty, every line
    end, a block that is never ended). Each is read in a session of its own."""
    corpus = header_corpus()
    with session_scope(world.factory) as session:
        inbox = folder_by_role(session, mailbox_of(session, ALICE).id, SpecialFolder.INBOX)
        assert inbox is not None
        ids = {
            name: create_item(session, folder=inbox, subject="x", size=len(raw), mime_blob=raw).id
            for name, raw in corpus.items()
        }
    assert sum(len(raw) >= LARGE_BLOB_BYTES for raw in corpus.values()) >= 90, "large ones"
    assert sum(len(raw) < LARGE_BLOB_BYTES for raw in corpus.values()) >= 60, "and small ones"
    read = []
    for name, item_id in ids.items():
        with session_scope(world.factory) as session:
            item = session.get(Item, item_id)
            assert item is not None
            read.append((name, read_headers(item)))
    # (a builder draws the boundary of a calendar request at random: the boundaries are made one)
    shown = re.sub(r"=+\d{15,}==", "=BOUNDARY==", repr(read))
    assert _digest(shown) == GOLDEN_HEADERS


# --------------------------------------------------------------------------- #
# What a reply, a forward and a send of an updated draft hold when the message they answer is marked
# --------------------------------------------------------------------------- #

PHOTOS = 8  # MiB of photos, as the gates run


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy"])
@pytest.mark.parametrize("element", ["ReplyToItem", "ForwardItem"])
@big_body
async def test_a_reply_or_a_forward_holds_next_to_nothing_when_its_source_is_marked_answered(
    element: str,
    disposition: str,
    rig_for: Callable[[str, int], Awaitable[Rig]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit of an EWS ReplyToItem or ForwardItem marks the message it answers: an UPDATE of
    that row, which SQLite rebuilds whole, twice the MIME of a source of 8 MiB in its own memory
    (2.2 x, from the schema). What Python holds at that moment is the request and
    little more: at most 0.5 x the largest message the send stored, where 080f1e0 held 1.02 to
    1.07 x (a reply: the source's whole MIME, loaded through the ORM to read its References; a
    forward: the 8.1 MiB message it had composed). The margin: 0.02 x to 0.08 x now. (Fails on
    080f1e0.)"""
    rig = await rig_for("ews_reply_sendonly", PHOTOS)
    send = await make_ews_response(rig, element, disposition)
    live, message = await alive_when_the_source_is_marked(send, rig.world, monkeypatch)
    assert live, "the source was not marked answered"
    assert max(live) <= 0.5 * message, (
        f"{max(live) / message:.2f} x the message was alive when the source was marked "
        "(1.0 x before the item)"
    )


@pytest.mark.parametrize("forward", [False, True], ids=["a reply", "a forward"])
@big_body
async def test_the_web_holds_next_to_nothing_when_the_original_is_marked_answered(
    forward: bool,
    rig_for: Callable[[str, int], Awaitable[Rig]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The web's Send of a reply to, or of a forward of, a message of 8 MiB marks the original
    answered with the prepared message let go of: at most 0.5 x the message alive then (a forward:
    0.10 x now, where 080f1e0 held 1.83 x, the wire message and the decoded files of its reading;
    a reply holds none of it, it is a few hundred bytes: 0.05 x, and it passes on 080f1e0 as
    well)."""
    rig = await rig_for("web_forward", PHOTOS)
    send = await make_web_answer(rig, forward)
    live, message = await alive_when_the_source_is_marked(send, rig.world, monkeypatch)
    assert live, "the original was not marked answered"
    assert max(live) <= 0.5 * message, (
        f"{max(live) / message:.2f} x the message was alive when the original was marked "
        "(1.84 x for a forward before the item)"
    )


@big_body
async def test_a_forward_does_not_hold_the_message_it_composed_while_it_files_its_sent_copy(
    rig_for: Callable[[str, int], Awaitable[Rig]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ForwardItem stamps the message it composed (a copy), and the composed one was held until
    the request ended, beside the stamped copy and the decoded files of the reading that files the
    Sent copy (2.84 x at its peak). It is let go of when the stamped copy exists.
    The response is prepared before the transaction, and the Sent copy is stored from the reading
    that was made of it there (``store_delivery``; ``deliver`` made that reading in the transaction,
    when the copy was filed), so what Python holds at the store is the stamped message and the
    decoded files of its reading: 1.74 x the message, measured (1.01 x at ``deliver`` before the
    item, when the reading was still to be made; 2.0 x on 080f1e0). The composed message held as
    well would be 2.74 x: the bound, 2.0 x, tells the two apart. (Fails on ae00a0f, where the Sent
    copy was filed by ``deliver``: nothing is stored by ``store_delivery`` to be measured.)"""
    rig = await rig_for("ews_forward_saved", PHOTOS)
    send = await make_ews_response(rig, "ForwardItem", "SendAndSaveCopy")
    held: list[int] = []
    real = createitem.store_delivery
    base = 0

    def storing(*args: Any, **kwargs: Any) -> Any:
        gc.collect()
        held.append(tracemalloc.get_traced_memory()[0] - base)
        return real(*args, **kwargs)

    monkeypatch.setattr(createitem, "store_delivery", storing)
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        await send.run()
    finally:
        tracemalloc.stop()
    message = stored_message(rig.world)
    assert held, "the Sent copy was not stored by CreateItem"
    assert max(held) <= 2.0 * message, f"{max(held) / message:.2f} x the message alive then"


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(
            lambda rig: make_ews_response(rig, "ReplyToItem", "SendAndSaveCopy"), id="a reply"
        ),
        pytest.param(
            lambda rig: make_ews_response(rig, "ForwardItem", "SendAndSaveCopy"), id="a forward"
        ),
        pytest.param(
            lambda rig: make_ews_update_send(rig, "SendAndSaveCopy"), id="an update, edited"
        ),
        pytest.param(
            lambda rig: make_update_flag_send(rig, "SendAndSaveCopy"), id="an update, not edited"
        ),
    ],
)
@big_body
async def test_a_message_of_megabytes_is_never_loaded_through_the_orm_by_these_sends(
    make: Callable[[Rig], Awaitable[Send]], rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """A reply to a message of 2 MiB, a forward of it, and an UpdateItem that sends a draft (one
    its edit rewrote, and one it did not) load no MIME onto an item: the statement that the ORM
    loads a deferred column with (``SELECT item.mime_blob AS item_mime_blob``) is not made, and, in
    the blob store's form, the accessor's attribute read is not made either (``ACCESSOR_LOAD``;
    the files these sends compose from are read, as they must be). The source's References are read
    from its header block, and the draft is read as a snapshot by blob I/O. (Fails on 080f1e0 for a
    reply and for both updates; a forward never read its source's MIME that way.)"""
    rig = await rig_for("ews_reply_sendonly", 2)
    send = await make(rig)
    with statements() as seen:
        await send.run()
    assert ormloads(seen) == []


@pytest.mark.parametrize("mib", SIZES)
@pytest.mark.parametrize("path", list(EXTRA_PATHS))
@big_body
async def test_a_path_makes_the_parses_it_is_pinned_at(
    path: str, mib: int, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """Every path of the gates' ``EXTRA_PATHS`` under the lock probe, at 1 MiB and at 8 MiB of
    photos: the whole-message parses it makes are the ones it is pinned at (one for the web's Send
    of a forward, for an UpdateItem that sends a draft it edited and for a
    forward that files its Sent copy, which read its message again for the blind recipients the
    copy keeps; none for the sends that read no message of that size; the reason of each is in the
    gates' ``TWO_READS`` and ``UNREAD``). (Fails on 080f1e0 for an UpdateItem: it parsed its message
    three or four times, once for the check against the rows, once for the reading, and for each
    copy; and for a web forward, 2, and a reply that read its source.)"""
    maker, expected = EXTRA_PATHS[path]
    rig = await rig_for(path, mib)
    send = await maker(rig)
    probe, _ = await counted(path, mib, send.run)
    probe.assert_whole_parses(expected)


# --------------------------------------------------------------------------- #
# UpdateItem with a sending disposition
# --------------------------------------------------------------------------- #


def update_flag_body(item_id: str, disposition: str) -> bytes:
    """An UpdateItem that marks the draft read (a change the MIME does not carry) and sends it."""
    return _ews_body(
        f'<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="{disposition}">'
        "<m:ItemChanges><t:ItemChange>"
        f"<t:ItemId Id={quoteattr(item_id)}/>"
        '<t:Updates><t:SetItemField><t:FieldURI FieldURI="message:IsRead"/>'
        "<t:Message><t:IsRead>true</t:IsRead></t:Message>"
        "</t:SetItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


async def make_update_flag_send(rig: Rig, disposition: str) -> Send:
    """:func:`make_ews_update_send` for an update that leaves the draft's MIME as it is: the stored
    MIME is what is sent (a warm-up draft of 300 KiB first)."""
    client = rig.client
    assert client is not None

    def draft(size: int, seed: int) -> Item:
        raw = photos_message(size, to=f"{BOB}, {CAROL}", sender=ALICE, seed=seed)
        return store(rig.world, raw, SpecialFolder.DRAFTS)

    warm = draft(300 * KIB, 9)
    await _ews_post(client, update_flag_body(ews_id(rig.world, warm), disposition))
    big = draft(rig.mib * MIB, 2)
    body = update_flag_body(ews_id(rig.world, big), disposition)
    return Send(lambda: _ews_post(client, body), big.size or 0)


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy"])
@big_body
async def test_an_update_that_leaves_the_mime_alone_sends_it_reading_it_once(
    disposition: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """An UpdateItem that only marks a draft read sends the MIME the draft holds. The draft is read
    as a snapshot by blob I/O, once (one parse, its reading shared by every copy). On 080f1e0 the
    MIME was loaded through the ORM, parsed to check it against the rows, parsed again for the
    reading and once more for each copy: four parses. (Fails on 080f1e0.)"""
    rig = await rig_for("ews_update_saved", PHOTOS)
    send = await make_update_flag_send(rig, disposition)
    probe, _ = await counted("ews_update_flag", PHOTOS, send.run)
    probe.assert_whole_parses(1)


@big_body
async def test_an_update_that_leaves_the_mime_alone_peaks_at_three_times_its_message_or_less(
    rig_for: Callable[[str, int], Awaitable[Rig]],
) -> None:
    """The same, at 8 MiB of photos: Python and SQLite together at once, the way the gates count,
    at most 2.85 x the message (2.23 x now, set by the UPDATE of the draft's row, which SQLite
    rebuilds whole: 2.2 x; 3.02 x on 080f1e0, which also held the MIME). Not a gate of the suite's:
    the gates keep the paths of ``EXTRA_PATHS``, and this one is the same send. (Fails on
    080f1e0.)"""
    rig = await rig_for("ews_update_saved", PHOTOS)
    send = await make_update_flag_send(rig, "SendAndSaveCopy")
    peak = await peak_of_send(send, rig.world)
    assert peak.multiple <= 2.85, peak.describe()


@big_body
async def test_the_message_composed_for_an_edited_draft_is_the_one_buffer_it_is_sent_from(
    rig_for: Callable[[str, int], Awaitable[Rig]],
) -> None:
    """The edit of a draft (a new subject) writes the draft's MIME again, with LF line ends, and
    the send is made of the message composed from the rows with CRLF line ends, in one buffer: the
    stored MIME is not read back, parsed, or held beside it. Python alone, at its highest, holds
    at most 2.2 x the message (the message composed, its reading's decoded photos and the draft's
    files in the snapshot: 1.86 x now, 4.6 x on 080f1e0 with the stored MIME, the recomposed one,
    the wire copy and the photos). (Fails on 080f1e0.)"""
    rig = await rig_for("ews_update_saved", PHOTOS)
    send = await make_ews_update_send(rig, "SendAndSaveCopy")
    peak = await peak_of_send(send, rig.world)
    assert peak.measured.python <= 2.2 * peak.message, peak.describe()
    assert peak.multiple <= 2.2, peak.describe()


def test_a_draft_that_is_recomposed_is_read_as_its_rows_and_the_header_block_of_its_mime(
    world: World,
) -> None:
    """``read_recomposed_draft``: the rows' columns, every file, and the header block of the
    stored MIME (through its first blank line, as it is stored), with the decision that the MIME is
    composed from the rows and no reading of the stored MIME at all. (Fails on 080f1e0: there is no
    such function.)"""
    raw = photos_message(400 * KIB, to=f"{BOB}, {CAROL}", sender=ALICE, seed=7)
    draft = store(world, raw, SpecialFolder.DRAFTS)
    with session_scope(world.factory) as session:
        item = session.get(Item, draft.id)
        assert item is not None
        snapshot = outgoing.read_recomposed_draft(session, item)
        assert not Item.mime_blob.held(item), "the stored MIME was not loaded onto the item"
    assert snapshot.decision is not None
    assert snapshot.decision.relays is False
    assert snapshot.decision.reading is None
    assert snapshot.files_read and len(snapshot.attachments) == 8
    assert all(a.content for a in snapshot.attachments)
    head = snapshot.mime_blob
    assert head is not None and head.endswith(b"\r\n\r\n") and raw.startswith(head)
    assert len(head) < 1000, "the header block, not the message"


def test_a_draft_that_cannot_be_recomposed_is_read_as_any_stored_draft_is(world: World) -> None:
    """A signed or encrypted draft is not rewritten by an edit, and what is sent of it is the
    stored message: ``read_recomposed_draft`` reads it whole and relays it, as the decision of
    ``read_draft_for_send`` says. (Fails on 080f1e0: there is no such function.)"""
    raw = sc._signed_draft()  # noqa: SLF001
    draft = store(world, raw, SpecialFolder.DRAFTS)
    with session_scope(world.factory) as session:
        item = session.get(Item, draft.id)
        assert item is not None
        snapshot = outgoing.read_recomposed_draft(session, item)
    assert snapshot.decision is not None and snapshot.decision.relays is True
    assert snapshot.mime_blob == raw


# --- the composer is idempotent on its own output: why the edited draft may be composed again ----


@pytest.fixture
def pinned_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """The multipart boundary the generator draws, the same each time."""
    monkeypatch.setattr(random, "randrange", lambda _n: 123456789)


@pytest.mark.usefixtures("pinned_boundaries")
@pytest.mark.parametrize("name", list(t18.DRAFTS))
def test_the_composer_is_its_own_fixed_point(name: str) -> None:
    """The message an UpdateItem sends is composed from the draft's rows with the header block of
    the MIME it has just written from them (``read_recomposed_draft``), where the code before
    the item sent that MIME (LF line ends) with its line ends made CRLF. They are the same bytes
    because composing is idempotent: composing again from the rows, with what the composer wrote
    as the previous MIME, gives that message, and the CRLF composition is its line ends made CRLF.
    On every draft of ``test_last_paths.DRAFTS`` (text and HTML bodies of every line break,
    inline images, files of every size around the base64 line, a Bcc, an alias From, a previous
    MIME, stated properties). (Passes on 080f1e0: a property of the composer.)"""
    rows, previous, _bcc = t18.DRAFTS[name]
    item = t18.draft_of(**rows)
    mailbox = item.folder.mailbox
    first = compose.compose_from_store(mailbox, item, previous=previous, bcc_header=False)
    again = compose.compose_from_store(mailbox, item, previous=first, bcc_header=False)
    assert again == first
    crlf = compose.compose_crlf_from_store(mailbox, item, previous=first, bcc_header=False)
    assert crlf == crlf_endings(first)


@pytest.mark.usefixtures("pinned_boundaries")
def test_the_composer_is_its_own_fixed_point_whatever_headers_it_carries_over() -> None:
    """The same, with a previous MIME of 400 random header blocks (fields twice, folded, empty,
    with accents raw and as encoded words, every line end, a block that is never ended, the headers
    the rows own and the ones the composer retires among them). (Passes on 080f1e0.)"""
    rng = random.Random(1907)
    composed = 0
    for case in range(400):
        previous = random_message(rng, large=False)
        item = t18.draft_of(
            "Body, caf\xe9\n" * rng.randint(0, 3),
            to=("bob@example.com", "carol@remote.example"),
            bcc=("dan@remote.example",) if rng.random() < 0.5 else (),
            html=rng.random() < 0.3,
        )
        mailbox = item.folder.mailbox
        try:
            first = compose.compose_from_store(mailbox, item, previous=previous, bcc_header=False)
        except Exception:  # noqa: BLE001 - a previous MIME the composer refuses is not composed from
            continue
        composed += 1
        again = compose.compose_from_store(mailbox, item, previous=first, bcc_header=False)
        assert again == first, f"case {case}"
    assert composed >= 300


# --- UpdateItem's send is what it was: the code before the item, next to the new one -------------


def update_context(session: Session) -> EwsContext:
    """What UpdateItem's handler is given for Alice: her session, her mailbox and her access."""
    header, request = parse_envelope(
        build_request_envelope(sc.update_xml("AAAA", "SendOnly", "flag")).encode("utf-8")
    )
    principal = user_by_address(session, ALICE)
    assert principal is not None
    access = build_access_context(session, principal, mailbox_of(session, ALICE), header)
    return EwsContext(
        session=session,
        user=principal,
        mailbox=access.effective_mailbox,
        access=access,
        request=request,
        header=header,
    )


def updated_and_sent(env: sc.Env, mid: int, *, save: bool, edit: bool) -> str:
    """What UpdateItem does with a draft, in one transaction: the edit (a new subject: the MIME is
    composed again from the rows and written with the item's row, ``compose.refresh_mime`` and
    ``update_item`` as ``_apply_item_change`` calls them; or none that the MIME carries: the draft
    is marked read) and the send. Returns the answer."""
    with session_scope(env.factory) as session:
        ctx = update_context(session)
        item = session.scalar(
            select(Item).where(Item.mailbox_id == ctx.mailbox.id, Item.mid == mid)
        )
        assert item is not None
        recomposed = False
        if edit:
            columns: dict[str, object] = {"subject": "Final subject"}
            with session.no_autoflush:
                for name, value in columns.items():
                    setattr(item, name, value)
                if compose.refresh_mime(ctx.mailbox, item):
                    columns["mime_blob"], columns["size"] = item.mime_blob, item.size
                    recomposed = True
                update_item(session, item, **columns)
            columns.pop("mime_blob", None)
        else:
            with session.no_autoflush:
                update_item(session, item, is_read=True)
        try:
            send_stored_item(ctx, item, save_copy=save, saved_folder=None, recomposed=recomposed)
        except SendRefusedError as refused:
            return refused.code
    return "NoError"


#: The drafts the send is held to the digests of the code before the item on: the shapes of the
#: scenarios, without the sweep of file sizes (the scenarios hold those to the digests).
_SENT_DRAFTS = [name for name in sc.DRAFTS_219 if not name.startswith("three photos of")]
_SENT_DRAFTS += ["three photos of 58368 bytes", "three photos of 1 bytes"]


@pytest.mark.parametrize(
    ("edit", "save"),
    [(True, False), (True, True), (False, True)],
    ids=["edited, SendOnly", "edited, SendAndSaveCopy", "marked read, SendAndSaveCopy"],
)
@pytest.mark.parametrize("name", _SENT_DRAFTS)
@big_body
async def test_an_updated_draft_is_sent_as_the_code_before_the_item_sent_it(
    name: str, edit: bool, save: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The draft updated and sent in one transaction as UpdateItem does, by the new send, whose
    draft is read as a snapshot, whose message is read once, and which composes the CRLF message
    from the rows when the edit has just written the MIME from them. The answer is the old send's
    and so is everything stored and queued (the wire bytes, the Sent copy with the Bcc rows kept,
    the copies of local recipients, what is left of a draft that was refused), and each refusal is
    the one the old send made: a From the caller may not use, nobody to send to, a header block
    over the limit, a message that is not a mail note. They are held to digests
    (``GOLDEN_UPDATED_SENDS``) recorded on 2026-11-07 from a verbatim copy of
    ``send_stored_item`` of 080f1e0, which this test used to run beside the new one."""
    build, after = sc.DRAFTS_219[name]
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        draft = sc.store(env, build(), SpecialFolder.DRAFTS)
        if after is not None:
            after(env, draft)
        answer = updated_and_sent(env, draft.mid, save=save, edit=edit)
        seen = (answer, sc.digest(sc.dump_world(env.factory)), numbers_of(env.factory))
    assert _digest(seen) == GOLDEN_UPDATED_SENDS[name, edit, save], (name, edit, save)


def numbers_of(factory: sessionmaker[Session]) -> list[Any]:
    """The change numbers a send leaves, which the digests of ``dump_world`` leave out: every item's
    (and the number it was added to its folder at), every tombstone's, and each mailbox's counters:
    the numbers the devices that sync order what they are told by. The same sends, in the same
    order, take the same numbers."""
    found: list[Any] = []
    with session_scope(factory) as session:
        for mailbox in session.scalars(select(Mailbox).order_by(Mailbox.id)):
            found.append(
                ("mailbox", mailbox.id, mailbox.next_object_id, mailbox.next_change_number)
            )
        for item in session.scalars(select(Item).order_by(Item.id)):
            found.append(
                ("item", item.mailbox_id, item.mid, item.change_number, item.added_to_folder_cn)
            )
        for stone in session.scalars(select(ItemTombstone).order_by(ItemTombstone.id)):
            found.append(
                ("tombstone", stone.mailbox_id, stone.folder_fid, stone.mid, stone.change_number)
            )
    return found


# --------------------------------------------------------------------------- #
# The web's Send: the commit takes the prepared message out of the prepared send
# --------------------------------------------------------------------------- #


@big_body
async def test_the_commit_of_a_web_send_takes_the_message_out_of_the_prepared_send(
    rig_for: Callable[[str, int], Awaitable[Rig]],
) -> None:
    """The prepared send is held by the route, and by the worker's call, until the request ends: the
    commit empties it once the rows are written (the wire message and the reading of it go with
    what was taken), so that nothing holds them while the original of a reply or a forward is
    marked answered. A second commit of the same prepared send is answered ``already`` as ever,
    before it looks at the message. (Fails on 080f1e0: the prepared send keeps its message.)"""
    rig = await rig_for("web_forward", 1)
    world = rig.world
    original = inbox_source(world, 300 * KIB, 5)
    mailbox_id, user_id, data, mid = web_answer_draft(world, original, forward=True)
    with session_scope(world.read_factory) as session:
        facts = drafts.read_send(session, mailbox_id, user_id, data, mid)
    prepared = drafts.prepare_web_send(facts, DEFAULT_LIMITS)
    del facts
    assert prepared.submission is not None and prepared.refusal is None
    with session_scope(world.factory) as session:
        assert drafts.commit_web_send(session, mailbox_id, user_id, data, prepared).status == "sent"
    assert prepared.submission is None, "the prepared send still holds the message it sent"
    with session_scope(world.factory) as session:
        assert (
            drafts.commit_web_send(session, mailbox_id, user_id, data, prepared).status == "already"
        )
    with session_scope(world.factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 1


# --------------------------------------------------------------------------- #
# EAS SmartForward's Forwardees form: the message and nothing else is alive while it is submitted
# --------------------------------------------------------------------------- #


async def make_forwardees_send(rig: Rig, comment: str) -> Send:
    """A SmartForward in its Forwardees form, forwarding an appointment with ``comment`` (a warm-up
    one first). Item 2-21 caps a comment at 1 MiB of UTF-8, so the comments of the tests are made
    to a size in bytes (``one_reading_scenarios.comment_of_bytes``)."""
    client = rig.client
    assert client is not None
    env = sc.Env(rig.world.factory, rig.world.read_factory, client, [])
    phone = EasClient(client, username=ALICE, password=PASSWORD, device_id="phone-1")
    fid, mid = await sc.calendar_item(env, phone)
    warm = sc.forwardees_request(fid, mid, "fw-warm", "Come to the planning meeting.\n")
    assert await phone.send("SmartForward", warm) is None
    # (the request is encoded here, before anything is counted, as the gates build theirs)
    url, body = _eas_request("SmartForward", sc.forwardees_request(fid, mid, "fw-big", comment))

    async def run() -> None:
        await _eas_post(client, url, body)

    return Send(run, len(comment.encode("utf-8")))


@big_body
async def test_the_forwardees_form_holds_only_its_message_when_it_is_submitted(
    rig_for: Callable[[str, int], Awaitable[Rig]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forward with a comment of 1 MiB, the longest the form takes (this test sent
    2 MiB, and a comment over the cap is refused now): when the message is handed to
    ``prepare_submission`` (which makes its wire copy and reads it for the Sent copy; the form
    once handed it to ``submit``, inside the write transaction, and this test was on that
    name), what Python holds above the start of the request is the message itself and the text the
    request carries (the comment, decoded from the WBXML body, which the request's tree keeps): at
    most 2.5 x the message (2.0 x now). The comment's own copy and the message tree that
    ``set_content`` made of it were held too on 080f1e0 (5.0 x between them and the rest). (Fails
    on 080f1e0. Measured again at the cap: 2.07 x now, 4.16 x on 080f1e0.)"""
    rig = await rig_for("ews_sendonly", 1)
    comment = sc.comment_of_bytes(sendmail.FORWARDEES_COMMENT_MAX_BYTES)
    send = await make_forwardees_send(rig, comment)
    seen: list[tuple[int, int]] = []
    real = sendmail.prepare_submission
    base = 0

    def submitting(raw: bytes, *args: Any, **kwargs: Any) -> Any:
        gc.collect()
        seen.append((tracemalloc.get_traced_memory()[0] - base, len(raw)))
        return real(raw, *args, **kwargs)

    monkeypatch.setattr(sendmail, "prepare_submission", submitting)
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        await send.run()
    finally:
        tracemalloc.stop()
    assert len(seen) == 1, "the form submitted its message once"
    held, message = seen[0]
    assert held <= 2.5 * message, (
        f"{held / message:.2f} x the message was alive when it was submitted"
    )


#: (draft, edit, save) -> the digest of (answer, ``sc.digest`` of the world, change numbers) after
#: UpdateItem's send, recorded 2026-11-07 from the verbatim copy of 080f1e0's
#: ``send_stored_item`` that the test used to run beside the new one (``untested_paths_before.py``).
#: Those of the drafts that have a Date and are sent were recorded again when such a draft got the
#: time it is sent for its Date.
GOLDEN_UPDATED_SENDS: dict[tuple[str, bool, bool], str] = {
    ("a plain note", True, False): "83c5c162bc31be1190d611c4",
    ("a plain note", True, True): "5a41af3bf74983b28eda632f",
    ("a plain note", False, True): "4c30f8335df67f7fc77eaf25",
    ("a note with no Date or Message-ID", True, False): "12709fc9b36b3a240c742917",
    ("a note with no Date or Message-ID", True, True): "2ebb4ea25653205005f35ddf",
    ("a note with no Date or Message-ID", False, True): "c394f31c3391b725f4b71b47",
    ("a note with a Bcc header", True, False): "83c5c162bc31be1190d611c4",
    ("a note with a Bcc header", True, True): "5a41af3bf74983b28eda632f",
    ("a note with a Bcc header", False, True): "be9901e9bfe7669460b88228",
    ("a note with a Bcc header and a Bcc row", True, False): "a2dbeafca0cd3c6f4e8056c0",
    ("a note with a Bcc header and a Bcc row", True, True): "990d92ee78347c53e0d112ea",
    ("a note with a Bcc header and a Bcc row", False, True): "e54a58c989459675f8fc4c4c",
    ("nine small photos with a Bcc header", True, False): "a621b0f2d523a0405526a35d",
    ("nine small photos with a Bcc header", True, True): "fd7a4164afa5031347540fdd",
    ("nine small photos with a Bcc header", False, True): "2e5dde8914e46f64bb5f37c3",
    ("nine large photos with a Bcc header", True, False): "dffc5634351d5982aa4a4fcd",
    ("nine large photos with a Bcc header", True, True): "6f690049705e8ba0bcf65f87",
    ("nine large photos with a Bcc header", False, True): "7acc8c6e68adb2620bcd7d55",
    ("nine large photos with a Bcc row", True, False): "bb1098144e5ca12c01425326",
    ("nine large photos with a Bcc row", True, True): "7aeace16c35fd1fa51c8bf81",
    ("nine large photos with a Bcc row", False, True): "882d60f3d9f3385b735dfbd4",
    ("nine large photos, no Date or Message-ID", True, False): "f6e424943dcfd52ba9c1b02a",
    ("nine large photos, no Date or Message-ID", True, True): "95120582b1728143aeada807",
    ("nine large photos, no Date or Message-ID", False, True): "3a971287ed86222d70f0a59c",
    ("html with inline images", True, False): "ac1d9b9c03cee97e4a2d01a6",
    ("html with inline images", True, True): "cde410a83cd99f262e617ecd",
    ("html with inline images", False, True): "ebe4ff8ff520962f9708f954",
    ("an alias From and Bcc rows", True, False): "5f7065d25374e8bac2f50904",
    ("an alias From and Bcc rows", True, True): "49b88e59c3f510dcb10848b2",
    ("an alias From and Bcc rows", False, True): "01df38d50a0c7b97b2a9ceb3",
    ("an alias From and a large message", True, False): "f2aefbb49a254f6f8110db21",
    ("an alias From and a large message", True, True): "da705957c0a2ed9a3ffd3b76",
    ("an alias From and a large message", False, True): "f79e5e73912f39fda6aeec53",
    ("bare LF line ends", True, False): "ace0aa1f2a9dfa4684972d12",
    ("bare LF line ends", True, True): "358d1743f66e6125ef17242b",
    ("bare LF line ends", False, True): "3701f5f5b279da3a594eb595",
    ("lone CR line ends", True, False): "0d84434ede85e8afa6132e88",
    ("lone CR line ends", True, True): "7845062d2d8dcad4d4cdb8df",
    ("lone CR line ends", False, True): "34127028d3e97f27eeb2894f",
    ("long folded headers", True, False): "4d967fde774f2dea3ad87f4b",
    ("long folded headers", True, True): "7899a7c1d4e2a19c1bd320c3",
    ("long folded headers", False, True): "525148300e541d569e478106",
    ("8-bit headers", True, False): "c315d1f4b7d4b53408b4a2c5",
    ("8-bit headers", True, True): "129a9d81bdd197fad0394d7c",
    ("8-bit headers", False, True): "dd85250dd744c2fa68bee43f",
    ("a word that decodes to a line break", True, False): "6b718844534fd33fb3c6a625",
    ("a word that decodes to a line break", True, True): "a897981a4bca0bd8eb6258a3",
    ("a word that decodes to a line break", False, True): "093920d51abf49e7b5c94dd0",
    ("a winmail.dat", True, False): "ad8b8444ed154d3c90e8a0dc",
    ("a winmail.dat", True, True): "2775f35e991eb44e08219acc",
    ("a winmail.dat", False, True): "ebba80a7f8fb17a209b917b0",
    ("a calendar request", True, False): "7cc2a46998560b281a5e2c0f",
    ("a calendar request", True, True): "b517883d0aebc3907ebd4346",
    ("a calendar request", False, True): "a1fa136fdd87596fe1d16c07",
    ("a signed message", True, False): "15efbce58eb458a7f2e3a57c",
    ("a signed message", True, True): "9b4f4df1de0b6116ca2eb6c3",
    ("a signed message", False, True): "9b4f4df1de0b6116ca2eb6c3",
    ("From someone else", True, False): "b75ea2b164c51896a386ae91",
    ("From someone else", True, True): "b75ea2b164c51896a386ae91",
    ("From someone else", False, True): "f19855a8cdd267695ead9b78",
    ("nobody to send to", True, False): "108fd36d697dfff9e2d728ad",
    ("nobody to send to", True, True): "108fd36d697dfff9e2d728ad",
    ("nobody to send to", False, True): "96430f71f46cb3a81d7cdc12",
    ("a header block over the limit", True, False): "19c8ccdc96d925d39d026b02",
    ("a header block over the limit", True, True): "19c8ccdc96d925d39d026b02",
    ("a header block over the limit", False, True): "0fabba4b841fb396c08f977d",
    ("three photos of 58368 bytes", True, False): "101b8130778b41421d2e0536",
    ("three photos of 58368 bytes", True, True): "f2bee86f2b875b6b8d97a29a",
    ("three photos of 58368 bytes", False, True): "0d13ffba481f170defc85dd6",
    ("three photos of 1 bytes", True, False): "7b17187125b08280328acd78",
    ("three photos of 1 bytes", True, True): "757acc954e642a17a586b459",
    ("three photos of 1 bytes", False, True): "5ac46bf7627bd99f05b1d006",
}
