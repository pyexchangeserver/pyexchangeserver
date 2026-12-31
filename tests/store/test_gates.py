"""The gates of the blob store, first.

The blob store moves every stored message's bytes into a shared, counted store.
Before any product code changes, the suite must hold every byte
a client or a recipient is served, and must measure what every path writes; then each later change
is judged against the code before it. The gates change no product code. They
are gates, not failing-first tests: they pass on 731926d, the code they were recorded on.

* **The baseline** (``test_the_recorded_tables_are_whole``): the five tables of digests that the
  earlier sending tests recorded, 518 in all (``GOLDEN`` 108, ``GOLDEN18`` 100, ``GOLDEN19`` 241,
  ``GOLDEN20`` 62, ``GOLDEN21`` 7), are all there and each has its scenario. They are asserted by
  their own files; a later item that dropped a case would drop the gate with it, and here it fails.
* **The new table** (``GOLDEN2B``): the shapes the old tables lack (``shared_store_scenarios.py``:
  no blank line, a header-only message, an empty one, header blocks and bodies and files at 256 KiB
  and either side of it, NUL and lone-CR bodies, the Mac's pair with a Bcc header, a rule's redirect
  with and without an ARC seal, EWS CopyItem, a message delivered to two mailboxes, a draft edited
  and sent, a web upload sequence, the delete of one of two copies, the move and the flag of a large
  message over EWS and EAS ...), each digested with the answer, the rows (item, recipients,
  attachments, properties, the queue) and **what is served** (``served_bytes.py``: EWS, EAS and the
  web, and the relay's message at a local SMTP peer with DKIM and ARC verified). Recorded on a
  ``git archive`` of 731926d with ``PYX_GOLDEN_DIR``, twice (the same), and asserted on the tree.
* **The write set** (``write_lock_probe.write_set``): the bytes each path asks the database to
  write, per table and column. A known write of N bytes reads N (``test_probe.py``); here a send of
  M bytes with F bytes of files read 3 M + 2 F for EAS SendMail on 731926d, and the other paths
  what the table ``COPIES_TODAY`` said. **Those figures were that code's.** The accessor moved a
  message and a file into the shared store (written once, by their SHA-256), and the same tests
  then read what the writers, unchanged, wrote over it (``WRITES_NOW``). The shared writers replaced
  them with the write bounds, at 8 MiB of photos (``BOUNDS``: a send <= 1.1 x its message
  and its files, a relayed draft's SendItem <= 1 MiB, a recomposed draft's SendItem and the web's
  Send <= 1.1 x M, an inbound message the same however many local recipients; the Mac's second
  request, a redirect, a CopyItem, a flag, a move and the settle <= 0.1 MiB).
* **The harness** (``scripts/send1_measure``): the bytes it counts are attributed to the table they
  went to (``blob_data`` among them), and it has the scenarios ``ews_copyitem``, ``ews_flag`` and
  ``delete_message``.

``PYX_GOLDEN_DIR=<dir>`` records ``GOLDEN2B`` instead of asserting it: each scenario's dump is
written to ``<dir>/<path>--<shape>.json`` and its digest appended to ``<dir>/golden.txt``. Run on a
``git archive`` of 731926d, with this file, ``write_lock_probe.py``, ``served_bytes.py`` and
``shared_store_scenarios.py`` copied into its ``tests/`` and
``PYTHONPATH=<archive>/src:<archive>/tests`` (the package is installed editable from the worktree
otherwise), it is how ``GOLDEN2B`` below was made; run on any version, it gives the dumps to
compare when a digest differs. ``PYX_WRITESET_TABLE=<file>`` appends a JSON line for every path the
write-set tests run: its figures, for the table of a report.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import func, select

import one_reading_scenarios as sc
import served_bytes
import shared_store_scenarios as s2b
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    OutboundMessage,
    SpecialFolder,
    session_scope,
)
from pyexchangeserver.store.models import Blob
from sending.test_data_slot import GOLDEN20, LF_CASES
from sending.test_forwardees_cap import GOLDEN21, SHAPES_21
from sending.test_gates import EXTRA_PATHS
from sending.test_gates import rig_for as rig_for  # noqa: F401
from sending.test_gates import rig_for_2_07 as rig_for_2_07  # noqa: F401
from sending.test_last_paths import GOLDEN18
from sending.test_one_reading import (
    ALICE,
    BOB,
    DORA,
    GOLDEN,
    KIB,
    MIB,
    PATHS,
    Rig,
    World,
    _compose_request,
    _create_item,
    _eas_post,
    _ews_body,
    _ews_post,
    make_inbound,
    photos_message,
    store,
)
from sending.test_one_reading import _cheap_passwords as _cheap_passwords  # noqa: F401
from sending.test_untested_paths import GOLDEN19
from write_lock_probe import BLOB_IO, BOUND, COPY, WriteSet, write_set

big_body = pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
RigFor = Callable[[str, int], Awaitable[Rig]]


# --------------------------------------------------------------------------- #
# The baseline: the tables the earlier sending tests recorded
# --------------------------------------------------------------------------- #

#: The recorded tables: (their name, the digests, how many there are, the cases they are for).
RECORDED: list[tuple[str, dict[Any, str], int, set[Any]]] = [
    ("GOLDEN (test_one_reading.py)", GOLDEN, 108, set(sc.CASES)),
    ("GOLDEN18 (test_last_paths.py)", GOLDEN18, 100, set(sc.CASES_218)),
    ("GOLDEN19 (test_untested_paths.py)", GOLDEN19, 241, set(sc.CASES_219)),
    ("GOLDEN20 (test_data_slot.py)", GOLDEN20, 62, set(LF_CASES)),
    ("GOLDEN21 (test_forwardees_cap.py)", GOLDEN21, 7, set(SHAPES_21)),
]


@pytest.mark.parametrize(
    ("name", "table", "count", "cases"), RECORDED, ids=[r[0] for r in RECORDED]
)
def test_the_recorded_tables_are_whole(
    name: str, table: dict[Any, str], count: int, cases: set[Any]
) -> None:
    """Each recorded table holds the digests it held when it was recorded, one for each case of its
    scenarios and none without one. (On 731926d the baseline is these five tables, each asserted by
    the test of its own file, and they pass.)"""
    assert len(table) == count, name
    assert set(table) == cases, name
    assert all(re.fullmatch(r"[0-9a-f]{24}", digest) for digest in table.values()), name


def test_the_baseline_is_five_tables_and_518_digests() -> None:
    assert sum(len(table) for _, table, _, _ in RECORDED) == 518


# --------------------------------------------------------------------------- #
# The new table: what is stored, served and sent, on the shapes the old ones lack
# --------------------------------------------------------------------------- #

GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


#: (path, shape) -> the digest of the dump of 731926d (``shared_store_scenarios.run_case_2b``), in
#: three parts, ``rows.served.wire`` (``shared_store_scenarios.fingerprint``), recorded twice on a
#: ``git archive`` of it: the two recordings are the same digests. The ``wire`` part of the five
#: ``rule_redirect`` and ``rule_redirect_arc`` entries was recorded again on the release (twice, the
#: same): a rule's redirect of outside mail is no longer DKIM-signed with our key, so the message
#: the relay sends is another one; their ``rows`` and ``served`` parts are those of 731926d. The
#: entries that send a draft were recorded again when it got the time it is sent for its Date.
GOLDEN2B: dict[tuple[str, str], str] = {
    ("delete_one_of_two", "a plain note"): "cb13330a.b3e763c8.e4ca1521",
    ("delete_one_of_two", "a winmail.dat"): "b039c4bb.20f14d51.e4ca1521",
    ("delete_one_of_two", "large photos"): "07cf47c6.81d771d0.e4ca1521",
    ("draft_edit_send", "a plain note"): "f09ffa2b.5ab24a5f.66ffece1",
    ("draft_edit_send", "large photos"): "fb94d0a4.3474446f.ddf34d78",
    ("draft_edit_send", "nine photos"): "523d2ad5.667d5ba9.41b91c82",
    ("eas_flag", "a plain note"): "4071aeb7.e5b35464.e4ca1521",
    ("eas_flag", "a signed message"): "4902647c.34eb1791.e4ca1521",
    ("eas_flag", "large photos"): "0ba830ec.b176a519.e4ca1521",
    ("eas_move", "a plain note"): "33346ef4.0be48fe4.e4ca1521",
    ("eas_move", "large photos"): "de1047f2.1d9d75aa.e4ca1521",
    ("eas_sendmail", "NUL bytes in the body"): "bd760ff6.a5d95ab8.9b00c626",
    ("eas_sendmail", "a body of 256 KiB"): "0d1b8dfa.80945a6f.e0059764",
    ("eas_sendmail", "a file of 256 KiB"): "8a0c0240.e9751ae1.ae9851ad",
    ("eas_sendmail", "a header block at the send limit"): "3002e165.c388bac3.f2d59368",
    ("eas_sendmail", "a header block of 256 KiB"): "41c03da8.e05ed137.e9086ed7",
    ("eas_sendmail", "a header block of 256 KiB and one"): "abcce2b3.b5d30574.a2e4c36d",
    ("eas_sendmail", "a header block over the send limit"): "3cfcb493.3884245f.e4ca1521",
    ("eas_sendmail", "empty"): "92ed9ac3.3884245f.e4ca1521",
    ("eas_sendmail", "header only"): "f1cd5954.bc525473.fe5c5648",
    ("eas_sendmail", "large photos, a Bcc header"): "454553a6.f6e30162.6d2b86e6",
    ("eas_sendmail", "lone CRs in the body"): "f884222f.0da20727.905e5e5d",
    ("eas_sendmail", "no blank line, no final CRLF"): "4538673c.dfa4d992.5a7a299f",
    ("ews_copyitem", "a body of 256 KiB"): "8373542b.65ecb669.e4ca1521",
    ("ews_copyitem", "a file of 256 KiB"): "a59f8b18.b138351d.e4ca1521",
    ("ews_copyitem", "a header block of 256 KiB"): "07030bea.58c99454.e4ca1521",
    ("ews_copyitem", "a plain note"): "f2285d08.c133cc5f.e4ca1521",
    ("ews_copyitem", "a threaded note"): "ed9bbb0c.31470ddc.e4ca1521",
    ("ews_copyitem", "a winmail.dat"): "d7f1607c.03584375.e4ca1521",
    ("ews_copyitem", "html with inline images"): "535e89f3.508842c6.e4ca1521",
    ("ews_copyitem", "large photos"): "7d9369c0.e0c6d51d.e4ca1521",
    ("ews_copyitem", "nine photos"): "b93a7edb.ebeaa2e8.e4ca1521",
    ("ews_flag", "a plain note"): "ab0f8a37.ff4b7e1e.e4ca1521",
    ("ews_flag", "a signed message"): "b6bd7d20.fec155bd.e4ca1521",
    ("ews_flag", "large photos"): "0c4dfb8c.6db2cb1e.e4ca1521",
    ("ews_move", "a plain note"): "7e1580de.0be48fe4.e4ca1521",
    ("ews_move", "a winmail.dat"): "2f2ab21d.b01ee275.e4ca1521",
    ("ews_move", "large photos"): "182b1d15.1d9d75aa.e4ca1521",
    ("ews_pair", "a note with a Bcc"): "0a27ca84.8f7ae035.52a776eb",
    ("ews_pair", "large photos, a Bcc header"): "5c65b538.1ca94621.6d2b86e6",
    ("ews_pair", "nine photos"): "244bef4f.069dd329.319be60a",
    ("ews_saveonly", "NUL bytes in the body"): "58baf9a9.cfcac50f.e4ca1521",
    ("ews_saveonly", "a body of 256 KiB"): "f0227fca.b308c0ae.e4ca1521",
    ("ews_saveonly", "a file of 256 KiB"): "fc81137f.342db8ca.e4ca1521",
    ("ews_saveonly", "a header block at the send limit"): "8e78ae46.c738eb4d.e4ca1521",
    ("ews_saveonly", "a header block of 256 KiB"): "28ee2b58.44d9b90b.e4ca1521",
    ("ews_saveonly", "a header block of 256 KiB and one"): "2afe2f05.af4330f2.e4ca1521",
    ("ews_saveonly", "a header block over the send limit"): "ed6a05a9.3884245f.e4ca1521",
    ("ews_saveonly", "a signed message"): "3b3bc16d.02ca3c91.e4ca1521",
    ("ews_saveonly", "empty"): "3bd8a7ca.3884245f.e4ca1521",
    ("ews_saveonly", "header only"): "b878dcd7.f600295e.e4ca1521",
    ("ews_saveonly", "large photos"): "28a1b99e.bf8b57a9.e4ca1521",
    ("ews_saveonly", "lone CRs in the body"): "68f8bb2e.936e7d87.e4ca1521",
    ("ews_saveonly", "no blank line, no final CRLF"): "d1ec0a55.c44e3a90.e4ca1521",
    ("ews_senditem", "8-bit text"): "3d7289c7.f1e9d6f9.fc4484e8",
    ("ews_senditem", "NUL bytes in the body"): "c836e4af.15043de2.02195a89",
    ("ews_senditem", "a blank line, then a body"): "ef959ee1.21996e1e.e4ca1521",
    ("ews_senditem", "a body of 256 KiB"): "31300cf2.7373a207.51bba574",
    ("ews_senditem", "a body of 256 KiB and one"): "e80bfb73.be17ee3c.f0db4f33",
    ("ews_senditem", "a body of 256 KiB less one"): "87ed7488.88439666.3d80f61f",
    ("ews_senditem", "a file of 256 KiB"): "53a09f63.885cc3d1.9fc8a1bf",
    ("ews_senditem", "a file of 256 KiB and one"): "be909235.364b133b.b130ca15",
    ("ews_senditem", "a file of 256 KiB less one"): "da8c901b.0684b4c1.6765b6c4",
    ("ews_senditem", "a header block at the send limit"): "cfd35a4a.b9de0173.2496e5a4",
    ("ews_senditem", "a header block of 256 KiB"): "10e83078.d2a79e46.f730e6a4",
    ("ews_senditem", "a header block of 256 KiB and one"): "55ab0a97.eba3dfcb.9f5d8f67",
    ("ews_senditem", "a header block of 256 KiB less one"): "c6089eab.f3938179.dc32ee63",
    ("ews_senditem", "a header block over the send limit"): "f6002641.11a34fd3.e4ca1521",
    (
        "ews_senditem",
        "a message our Authentication-Results vouches for",
    ): "366b28b7.d51197c0.e4ca1521",
    ("ews_senditem", "a signed message"): "30ccc933.041993b4.b4fc44c1",
    ("ews_senditem", "empty"): "b225bd3a.9d71859d.e4ca1521",
    ("ews_senditem", "header only"): "a2e2f2ef.93b7cfea.20028eb3",
    ("ews_senditem", "header only, bare LF"): "a2e2f2ef.93b7cfea.20028eb3",
    ("ews_senditem", "large photos"): "fdc4994f.5c8db0a4.08b67a25",
    ("ews_senditem", "lone CRs in the body"): "3fa5cff6.10cd0a5a.015dc046",
    ("ews_senditem", "no blank line, a final CRLF"): "656b5006.8ceb2aaa.073afc0b",
    ("ews_senditem", "no blank line, bare LF"): "656b5006.8ceb2aaa.073afc0b",
    ("ews_senditem", "no blank line, no final CRLF"): "656b5006.8ceb2aaa.073afc0b",
    ("ews_sendonly", "NUL bytes in the body"): "c4e8a3d0.bb214b85.9b00c626",
    ("ews_sendonly", "a body of 256 KiB"): "4643c5e7.92e0e553.e0059764",
    ("ews_sendonly", "a file of 256 KiB"): "a2e94636.7732b0ca.ae9851ad",
    ("ews_sendonly", "a header block at the send limit"): "bd45fd6b.55f50af9.f2d59368",
    ("ews_sendonly", "a header block of 256 KiB"): "0ef5c588.47751725.e9086ed7",
    ("ews_sendonly", "a header block of 256 KiB and one"): "a68eae0d.92a41d68.a2e4c36d",
    ("ews_sendonly", "a header block over the send limit"): "ed6a05a9.3884245f.e4ca1521",
    ("ews_sendonly", "empty"): "3bd8a7ca.3884245f.e4ca1521",
    ("ews_sendonly", "header only"): "7b362b5d.c584af57.fe5c5648",
    ("ews_sendonly", "large photos, a Bcc header"): "6cfa4d0d.059d2706.6d2b86e6",
    ("ews_sendonly", "lone CRs in the body"): "a6b6d2c8.94959cac.905e5e5d",
    ("ews_sendonly", "no blank line, no final CRLF"): "060fc443.52a40144.5a7a299f",
    ("inbound", "8-bit text"): "3f925ecd.2ce97803.e4ca1521",
    ("inbound", "NUL bytes in the body"): "cc368a3d.28748e46.e4ca1521",
    ("inbound", "a blank line, then a body"): "d2e61450.8170fe69.e4ca1521",
    ("inbound", "a body of 256 KiB"): "d3961d33.4f239deb.e4ca1521",
    ("inbound", "a body of 256 KiB and one"): "206170e6.d9c1f4fc.e4ca1521",
    ("inbound", "a body of 256 KiB less one"): "a3c7e754.78a1375e.e4ca1521",
    ("inbound", "a file of 256 KiB"): "886ac96b.c4d2b859.e4ca1521",
    ("inbound", "a file of 256 KiB and one"): "c8210a14.ea7a061e.e4ca1521",
    ("inbound", "a file of 256 KiB less one"): "5c1bb4b7.b96bb10b.e4ca1521",
    ("inbound", "a header block at the send limit"): "cd100321.28dae1fb.e4ca1521",
    ("inbound", "a header block of 256 KiB"): "b640806f.2d8229ce.e4ca1521",
    ("inbound", "a header block of 256 KiB and one"): "134d3b26.977f8aad.e4ca1521",
    ("inbound", "a header block of 256 KiB less one"): "ab310e80.bb9e24b1.e4ca1521",
    ("inbound", "a header block over the send limit"): "abe08e64.3884245f.e4ca1521",
    ("inbound", "a message our Authentication-Results vouches for"): "145c7f32.c1575ed4.e4ca1521",
    ("inbound", "a signed message"): "02edfbbc.44b9a14b.e4ca1521",
    ("inbound", "a winmail.dat"): "d86c6d32.fe732952.e4ca1521",
    ("inbound", "empty"): "cc863959.16399698.e4ca1521",
    ("inbound", "header only"): "b9a38696.b4b238b6.e4ca1521",
    ("inbound", "header only, bare LF"): "19b28f77.c2b0e335.e4ca1521",
    ("inbound", "large photos"): "995c41fd.26bb33c3.e4ca1521",
    ("inbound", "lone CRs in the body"): "afa78375.ae5abba2.e4ca1521",
    ("inbound", "no blank line, a final CRLF"): "d105b86c.8e18d723.e4ca1521",
    ("inbound", "no blank line, bare LF"): "833533e4.b9ff2ef1.e4ca1521",
    ("inbound", "no blank line, no final CRLF"): "3990231b.1dffd7a4.e4ca1521",
    ("inbound", "one TNEF entity"): "ffdf82ca.47a2e717.e4ca1521",
    ("inbound_two", "a plain note"): "c8069bb9.cb4cd454.e4ca1521",
    ("inbound_two", "a winmail.dat"): "7f5f230a.4ab51ec1.e4ca1521",
    ("inbound_two", "large photos"): "364204de.1d60935c.e4ca1521",
    ("inbound_two", "nine photos"): "0ea3e721.f34b58dd.e4ca1521",
    ("rule_redirect", "a plain note"): "9a87bd57.1255dc18.4b05b5da",
    ("rule_redirect", "large photos"): "b81c9361.26bb33c3.0615f21d",
    ("rule_redirect_arc", "a plain note"): "62317f91.a98c9f50.4a6c788c",
    ("rule_redirect_arc", "large photos"): "5d68fdd7.76d1d688.8af49d83",
    ("rule_redirect_arc", "nine photos"): "1e6767b7.e3beeba8.22554ea6",
    ("store", "8-bit text"): "dddeccfd.90199f56.e4ca1521",
    ("store", "NUL bytes in the body"): "b80ef567.8c0720f6.e4ca1521",
    ("store", "a blank line, then a body"): "d2e45f00.5765a5d7.e4ca1521",
    ("store", "a body of 256 KiB"): "63fe01f4.f9994e9f.e4ca1521",
    ("store", "a body of 256 KiB and one"): "2c7cb5fb.4af6bab2.e4ca1521",
    ("store", "a body of 256 KiB less one"): "d53baa85.26b26b46.e4ca1521",
    ("store", "a file of 256 KiB"): "f87aceea.91cede8c.e4ca1521",
    ("store", "a file of 256 KiB and one"): "55818328.43575b79.e4ca1521",
    ("store", "a file of 256 KiB less one"): "991a873a.28728036.e4ca1521",
    ("store", "a header block at the send limit"): "a5499809.e926e8fc.e4ca1521",
    ("store", "a header block of 256 KiB"): "1928cdde.70dc9173.e4ca1521",
    ("store", "a header block of 256 KiB and one"): "1ad9196d.c1df5c93.e4ca1521",
    ("store", "a header block of 256 KiB less one"): "70229242.afae83e9.e4ca1521",
    ("store", "a header block over the send limit"): "724a58cf.357f619f.e4ca1521",
    ("store", "a message our Authentication-Results vouches for"): "e0aa03a7.a8ad811a.e4ca1521",
    ("store", "a plain note"): "ba43b362.df0b2fd0.e4ca1521",
    ("store", "a signed message"): "4c0d4dc5.46f808fe.e4ca1521",
    ("store", "a threaded note"): "ae88dffb.fe295f4b.e4ca1521",
    ("store", "a winmail.dat"): "29ec3c2f.ff8b8051.e4ca1521",
    ("store", "empty"): "b235e3e8.3fc5634e.e4ca1521",
    ("store", "header only"): "a320b3ab.7bbb2072.e4ca1521",
    ("store", "header only, bare LF"): "2abacd32.bf663a4a.e4ca1521",
    ("store", "html with inline images"): "8398dc4b.641a1982.e4ca1521",
    ("store", "large photos"): "2272d82e.3ee61b00.e4ca1521",
    ("store", "lone CRs in the body"): "4b8eb478.9de615f4.e4ca1521",
    ("store", "nine photos"): "0f1282c5.52e99718.e4ca1521",
    ("store", "no blank line, a final CRLF"): "a2607b51.1b83e8db.e4ca1521",
    ("store", "no blank line, bare LF"): "7e80b518.8ceb8254.e4ca1521",
    ("store", "no blank line, no final CRLF"): "e10e155c.e0a9a2e2.e4ca1521",
    ("web_edit_send", "a short body"): "90ed3315.6908f358.ee50fbcc",
    ("web_edit_send", "an html body"): "8d239c09.9c06c152.7e43468b",
    ("web_upload_send", "large files"): "5d167715.db028a25.98abae8a",
    ("web_upload_send", "small files"): "cefc0600.58215847.4e6b20f1",
}


def errors_of(dump: Any) -> list[str]:
    """Every ``error`` entry of a served-bytes dump: a message the dump could not get served."""
    found: list[str] = []
    if isinstance(dump, dict):
        for key, value in dump.items():
            if key == "error":
                found.append(str(value))
            found.extend(errors_of(value))
    elif isinstance(dump, list):
        for value in dump:
            found.extend(errors_of(value))
    return found


#: The shape whose EAS and EWS answers the schema check cannot hold: the OPAQUE body of a message
#: with NUL bytes (the XML library refuses the text). Its cases, six, are the only ones that opt
#: out of ``no_schema_validation``; the other 152 are checked against the vendored schemas.
NUL_SHAPE = "NUL bytes in the body"


def _case(path: str, shape: str) -> Any:
    marks = [pytest.mark.no_schema_validation] if shape == NUL_SHAPE else []
    return pytest.param(path, shape, id=f"{path}: {shape}", marks=marks)


@pytest.mark.parametrize(("path", "shape"), [_case(p, s) for p, s in s2b.CASES_2B])
@big_body
async def test_what_is_stored_and_served_is_what_the_code_before_stored_and_served(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every path of ``shared_store_scenarios.MATRIX_2B`` on its shapes: the answer, the refusals
    logged, the rows of every copy (item, recipients, attachments, properties) and of the queue,
    what EWS, EAS and the web serve of every mail item (the bytes of the message and of each file,
    the size, the fields read from the message), the relay's message at a local peer with its DKIM
    and ARC verified, and the queue once the relay has been through it, digested. The digests are
    those of 731926d, where they were recorded.

    Every message is served: an entry that holds an error (a request of the dump that the server
    answered with one) is no record of what a client gets, and fails here. Every answer is checked
    against the vendored schemas, as in any other test, except those of the six cases of
    ``NUL_SHAPE`` (``no_schema_validation``): the check cannot hold the OPAQUE body of a message
    with NUL bytes, which the XML library refuses."""
    result = await s2b.run_case_2b(path, shape, tmp_path, monkeypatch)
    assert not errors_of(result["served"]), errors_of(result["served"])
    digest = s2b.fingerprint(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(path)}--{_slug(shape)}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden.txt", "a", encoding="utf-8") as table:
            table.write(f"{path}|{shape}|{digest}\n")
        return
    assert GOLDEN2B, "the digests of 731926d have not been recorded"
    recorded = GOLDEN2B[(path, shape)]
    changed = [
        part
        for part, now, then in zip(s2b.PARTS, digest.split("."), recorded.split("."), strict=True)
        if now != then
    ]
    assert not changed, (
        f"{path} / {shape}: what changed is {', '.join(changed)} ({digest}, recorded {recorded}); "
        "rows = what is stored and answered, served = what EWS, EAS and the web serve, "
        "wire = what the relay sends and what it leaves queued"
    )


def test_every_scenario_has_its_digest_and_every_digest_its_scenario() -> None:
    """A case added to the matrix without being recorded on 731926d fails here, and so does a digest
    whose case is gone."""
    assert set(GOLDEN2B) == set(s2b.CASES_2B)


def test_every_case_names_a_shape_that_exists() -> None:
    web_edits = {"a short body", "an html body"}
    for path, shape in s2b.CASES_2B:
        known = (
            s2b.WEB_UPLOADS
            if path == "web_upload_send"
            else web_edits
            if path == "web_edit_send"
            else s2b.SHAPES
        )
        assert shape in known, (path, shape)
    assert set(s2b.MATRIX_2B) == set(s2b.PATHS)


def test_the_boundary_shapes_are_the_sizes_they_are_named_for() -> None:
    """The shapes at 256 KiB are exactly there (the digests say nothing if a shape is a byte
    off): the header blocks, blank line counted in; the body; the decoded file."""
    shapes = s2b.SHAPES
    for name, size in (
        ("a header block of 256 KiB less one", 262143),
        ("a header block of 256 KiB", 262144),
        ("a header block of 256 KiB and one", 262145),
        ("a header block at the send limit", 262148),
        ("a header block over the send limit", 262149),
    ):
        raw = shapes[name]()
        assert raw.find(b"\r\n\r\n") + 4 == size, name
        assert raw.count(b"\r\n\r\n") == 1, name
    for name, size in (
        ("a body of 256 KiB less one", 262143),
        ("a body of 256 KiB", 262144),
        ("a body of 256 KiB and one", 262145),
    ):
        raw = shapes[name]()
        assert len(raw) - raw.find(b"\r\n\r\n") - 4 == size, name
    for name, size in (
        ("a file of 256 KiB less one", 262143),
        ("a file of 256 KiB", 262144),
        ("a file of 256 KiB and one", 262145),
    ):
        raw = shapes[name]()
        part = raw.split(b"filename=", 1)[1].split(b"\r\n\r\n", 1)[1].split(b"\r\n--B0", 1)[0]
        assert len(base64.b64decode(part)) == size, name
    assert shapes["empty"]() == b""
    assert b"\r\n\r\n" not in shapes["no blank line, no final CRLF"]()
    assert shapes["no blank line, no final CRLF"]()[-2:] != b"\r\n"
    assert shapes["header only"]().endswith(b"\r\n\r\n")
    assert b"\x00" in shapes["NUL bytes in the body"]()
    assert re.search(rb"\r(?!\n)", shapes["lone CRs in the body"]())


def test_a_fingerprint_says_which_of_the_three_parts_changed() -> None:
    base: dict[str, Any] = {
        "answer": "ok",
        "logs": [],
        "items": [1],
        "queue": [],
        "served": {"ews": {}},
        "wire": [],
        "queue_after": [],
    }
    rows, served, wire = s2b.fingerprint(base).split(".")
    assert all(re.fullmatch(r"[0-9a-f]{8}", part) for part in (rows, served, wire))
    for key, value, position in (
        ("items", [2], 0),
        ("answer", "no", 0),
        ("served", {"ews": {"a": []}}, 1),
        ("wire", [{"dkim": False}], 2),
        ("queue_after", [{"state": "failed"}], 2),
    ):
        changed = s2b.fingerprint({**base, key: value}).split(".")
        assert [a != b for a, b in zip(changed, (rows, served, wire), strict=True)] == [
            i == position for i in range(3)
        ], key
    # the part of a delete scenario that is only there when it was taken
    assert s2b.fingerprint({**base, "served_before": {}}).split(".")[1] != served


@big_body
async def test_a_dump_does_not_depend_on_the_key_or_on_the_moment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ARC-sealed redirect is signed by a key made for the process, at the moment it is sealed:
    the same path on the same message, run again with another key, digests the same (the values of
    the signatures are blanked, the ARC set is verified; the redirect of outside mail carries no
    DKIM signature of ours, as the sender's message is sent byte for byte)."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = await s2b.run_case_2b("rule_redirect_arc", "a plain note", tmp_path / "a", monkeypatch)
    monkeypatch.setattr(served_bytes, "_KEYS", None)  # a key of its own
    second = await s2b.run_case_2b("rule_redirect_arc", "a plain note", tmp_path / "b", monkeypatch)

    assert [w["arc"] for w in first["wire"]] == [{"cv": "pass", "reason": "success"}]
    assert [w["dkim"] for w in first["wire"]] == [None]
    assert s2b.fingerprint(first) == s2b.fingerprint(second)
    assert served_bytes.digest(first) == served_bytes.digest(second)


# --------------------------------------------------------------------------- #
# The write set of every send path
# --------------------------------------------------------------------------- #
#
# Recorded on 731926d, where a message was a column of each row that held it, these tests read 3 M +
# 2 F for an EAS SendMail (the message written into Bob's item, the outbound row and the Sent copy,
# and each file into Bob's and the Sent copy's rows). Since the accessor a message is its header
# block in the row and its body in the shared store, found by its SHA-256: the same bytes are
# written once whoever asks. The shared writers carry the blobs they have (they are hashed before
# the transaction, once), and the figures the accessor left here (``WRITES_NOW``, what the writers
# wrote over the store, path by path, at 1 MiB) are the write bounds now (:data:`BOUNDS`),
# at 8 MiB of photos.

WRITES_TABLE = os.environ.get("PYX_WRITESET_TABLE")

#: Where the bytes of a message's body and of a file go: one row of ``blob_data`` for each distinct
#: byte string, by blob I/O from 256 KiB and bound below it.
STORE = ("blob_data", "data")
#: The columns that held a message or a file until the accessor, and are written no more.
COLUMNS = (
    ("item", "mime_blob"),
    ("attachment", "content"),
    ("outbound_message", "mime_blob"),
)
#: The columns the header block of a message goes into (a few KiB, bound).
HEADS = (("item", "mime_head"), ("outbound_message", "mime_head"))


@dataclass(frozen=True)
class Bound:
    """The most that a send path may ask the database to write (the bytes of ``blob_data`` and of
    the header blocks): ``m`` times the message M it stores and ``f`` times the files F of its
    copy, plus ``flat`` bytes, all of it over the 1.1 bound (``why`` says what the
    path must write)."""

    m: float
    f: float
    why: str
    flat: int = 0

    def limit(self, message: int, files: int) -> float:
        return 1.1 * (self.m * message + self.f * files) + self.flat


#: The write set per path, at 8 MiB of photos: the path -> its bound. M is the message (the
#: longest one the send stores) and F the decoded files of the copy that holds it. On 731926d these
#: were 3 M + 2 F for an EAS SendMail (Bob's copy, the Sent copy and the outbound row each held the
#: message, and a file was in two of them) and 2 M + F for the MSA (Bob's copy, the outbound row).
BOUNDS: dict[str, Bound] = {
    "eas_sendmail": Bound(1, 1, "the body and each file, once, whoever holds them"),
    "eas_smartreply": Bound(1, 1, "the body and each file, once"),
    "eas_smartforward": Bound(1, 1, "the body once; the files are the source's (found)"),
    "ews_sendonly": Bound(1, 1, "the body and each file, once"),
    "smtp_587": Bound(1, 1, "the body and each file, once"),
    "smtp_25": Bound(1, 1, "the body and each file, once"),
    "ews_senditem": Bound(
        0, 0, "nothing but header blocks: the relayed draft's body and files are found", flat=MIB
    ),
    "ews_senditem_edited": Bound(
        1, 0, "the recomposed body (a new boundary) once; the files are the draft's"
    ),
    "web_send": Bound(1, 0, "the re-serialised body once; the files are the draft's"),
    "web_send_edited": Bound(1, 0, "the recomposed body once; the files are the draft's"),
    "inbound_1": Bound(1, 1, "the body and each file, once"),
    "inbound_2": Bound(1, 1, "the same bytes, whatever the number of local recipients"),
    "inbound_3": Bound(1, 1, "the same bytes, whatever the number of local recipients"),
}

#: (The two UpdateItem paths used to rewrite a row the send did not create:
#: the edit recomposed the draft's MIME in its transaction before the send, and what they wrote was
#: more than what they left stored. The send now composes its message from the draft's rows and the
#: draft is consumed, so the MIME is rewritten only when the send is refused, and these paths write
#: what they leave like the others.)

GATED_PATHS = {
    **{p: m for p, (m, _) in PATHS.items()},
    **{p: m for p, (m, _) in EXTRA_PATHS.items()},
    # (one message to three local mailboxes: Alice and Bob and Dora are all here)
    "inbound_3": lambda rig: make_inbound(rig, rcpts=(BOB, DORA, ALICE)),
}

Column = tuple[str, str]


def stored_sizes(world: World) -> dict[Column, dict[int, int | None]]:
    """The length of every message and file the rows hold (``None``: the row has none), by the
    attribute that holds it and row id: the length SQL has of it (``mime_len``, a blob's size)."""
    with session_scope(world.factory) as session:

        def lengths(row_id: Any, length: Any) -> dict[int, int | None]:
            return dict(session.execute(select(row_id, length)).tuples().all())

        return {
            ("item", "mime_blob"): lengths(Item.id, Item.mime_blob.size_sql()),
            ("attachment", "content"): lengths(Attachment.id, Attachment.content.size_sql()),
            ("outbound_message", "mime_blob"): lengths(
                OutboundMessage.id, OutboundMessage.mime_blob.size_sql()
            ),
        }


@dataclass
class Measured:
    """One send under the write-set probe, and the rows and blobs it made."""

    writes: WriteSet
    #: The length of the messages and files of the rows the send made, by attribute, sorted (rows
    #: with none left out).
    created: dict[Column, list[int]]
    #: The size of each blob the send made (a body, a file), sorted: what the store holds that it
    #: did not before.
    blobs: list[int]
    #: M, the longest message the send stored (an item's or the outbound row's), F, the files of
    #: the copy that holds it, and the length of its header block.
    message: int
    files: int
    head: int


async def measure_send(path: str, mib: int, rig_for: RigFor) -> Measured:
    """The write set of the send ``path`` makes at ``mib`` MiB of photos (its warm-up send first,
    the request built before the count), and what the rows it made hold."""
    rig = await rig_for(path, mib)
    send = await GATED_PATHS[path](rig)
    before = stored_sizes(rig.world)
    with session_scope(rig.world.factory) as session:
        known_blobs = session.scalar(select(func.coalesce(func.max(Blob.id), 0))) or 0
    with write_set() as writes:
        await send.run()
    after = stored_sizes(rig.world)
    created = {
        column: sorted(n for row, n in rows.items() if row not in before[column] and n is not None)
        for column, rows in after.items()
    }
    message, files, head = 0, 0, 0
    with session_scope(rig.world.factory) as session:
        blobs = sorted(session.scalars(select(Blob.size).where(Blob.id > known_blobs)))
        for item in session.scalars(
            select(Item).where(Item.id.notin_(list(before[("item", "mime_blob")])))
        ):
            size = len(item.mime_blob or b"")
            if size > message:
                message, head = size, len(item.mime_head or b"")
                files = sum(len(a.content or b"") for a in item.attachments)
        for outbound in session.scalars(
            select(OutboundMessage).where(
                OutboundMessage.id.notin_(list(before[("outbound_message", "mime_blob")]))
            )
        ):
            if len(outbound.mime_blob) > message:
                message, head = len(outbound.mime_blob), len(outbound.mime_head or b"")
    measured = Measured(writes, created, blobs, message, files, head)
    if WRITES_TABLE:
        row = {
            "path": path,
            "mib": mib,
            "message": message,
            "files": files,
            "head": head,
            "written": {f"{t}.{c}": writes.written(t, c) for t, c in (*COLUMNS, STORE, *HEADS)},
            "kinds": {
                f"{t}.{c}": {k: writes.written(t, c, kinds=k) for k in (BOUND, BLOB_IO, COPY)}
                for t, c in (*COLUMNS, STORE, *HEADS)
            },
            "created": {f"{t}.{c}": sum(sizes) for (t, c), sizes in created.items()},
            "blobs": blobs,
            "sizes": {f"{t}.{c}": writes.sizes(t, c) for t, c in (*COLUMNS, STORE, *HEADS)},
        }
        with open(WRITES_TABLE, "a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")
    return measured


@pytest.mark.parametrize("path", list(GATED_PATHS))
@big_body
async def test_what_a_send_asks_the_database_to_write_is_what_it_stores(
    path: str, rig_for: RigFor
) -> None:
    """The probe against the rows and the store themselves, on every send path the suite has (at 1
    MiB of photos, so that a message goes in by blob I/O and a file is bound): each blob a send
    leaves in the store was written into it once, in the same size, and the old columns are written
    with nothing (an empty value is no bytes). This is the probe counting right on the real paths;
    the bounds below (``BOUNDS``) are what the writers may do with it."""
    measured = await measure_send(path, 1, rig_for)
    written = sorted(measured.writes.sizes(*STORE))
    assert written == measured.blobs, (
        f"{path}: blob_data got {written} and the blobs the send made are {measured.blobs}\n"
        + measured.writes.describe()
    )
    for table, column in COLUMNS:
        # (a rule's send is a row made empty by the delivery and filled by whoever composes it)
        assert [n for n in measured.writes.sizes(table, column) if n] == [], (
            f"{path}: {table}.{column} is no longer written\n" + measured.writes.describe()
        )


@pytest.mark.parametrize("path", list(BOUNDS))
@big_body
async def test_a_send_writes_what_the_design_bounds_it_to(path: str, rig_for: RigFor) -> None:
    """The write bounds at 8 MiB of photos, in :data:`BOUNDS`: the bytes a send
    asks the database to write, the body and the files into ``blob_data`` and the header block of
    each row, are at most 1.1 x what the path must write -- the message and its files once,
    however many rows hold them (EAS SendMail read 3 M + 2 F on 731926d), a relayed draft's
    SendItem the header blocks alone, a recomposed draft's SendItem and the web's Send the new body
    only -- and whatever the number of local recipients (one, two, three). Nothing is copied inside
    SQLite."""
    measured = await measure_send(path, 8, rig_for)
    writes, message, files = measured.writes, measured.message, measured.files
    bound = BOUNDS[path]
    total = writes.written(*STORE) + sum(writes.written(t, c) for t, c in HEADS)
    assert message > 4 * MIB and files > 0
    assert total <= bound.limit(message, files), (
        f"{path}: {total:,} bytes written, at most {bound.limit(message, files):,.0f} "
        f"({bound.why}); M {message:,}, F {files:,}\n" + writes.describe()
    )
    assert writes.written(*STORE, kinds=COPY) == 0
    if path == "eas_sendmail":
        # the multiple it was on 731926d (3 M + 2 F), against the bound: 2.5 times as much
        assert 3 * message + 2 * files > 2.5 * total


@big_body
async def test_the_macs_second_request_writes_its_header_block_and_nothing_else(
    rig_for: RigFor,
) -> None:
    """The Mac sends twice: CreateItem SendOnly, then a SaveOnly copy of the same MIME into
    Sent Items. The second request's message is the first's (its body, its files); the Sent copy's
    header block differs (the client's Bcc header) and is a few KiB. At most 0.1 MiB written,
    at 8 MiB of photos (on 731926d the second request wrote 81 of the 208 MiB the pair wrote at 34
    MiB: its message and its files over again)."""
    rig = await rig_for("ews_mac_pair", 8)
    client = rig.client
    assert client is not None
    raw = photos_message(8 * MIB, seed=2)
    await _ews_post(client, _create_item(raw, "SendOnly"))
    with write_set() as writes:
        await _ews_post(client, _create_item(raw, "SaveOnly", "sentitems"))
    assert writes.written(*STORE) == 0, writes.describe()
    assert writes.written(*STORE) + sum(writes.written(t, c) for t, c in HEADS) <= MIB // 10
    assert all(writes.written(t, c) == 0 for t, c in COLUMNS)
    with session_scope(rig.world.factory) as session:
        assert session.scalar(select(func.count(Item.id)).where(Item.subject == "Photos")) == 2


@big_body
async def test_a_redirect_writes_nothing_the_delivery_did_not(
    rig_for: RigFor, tmp_path: Path
) -> None:
    """A rule's redirect resends the message it was delivered with, a header line or two more (the
    Auto-Submitted, the ARC seal): its outbound row shares the body of the stored message. The write
    set of an inbound message with the rule, at 8 MiB, is that of the same message without it, to
    within 0.1 MiB (the redirect's header block and its row)."""
    written = {}
    for path in ("inbound_1", "rule_redirect"):
        if written:  # (a second world of the fixture is made in a directory of its own)
            (tmp_path / "w1").mkdir()
        measured = await measure_send(path, 8, rig_for)
        written[path] = measured.writes.written(*STORE) + sum(
            measured.writes.written(t, c) for t, c in HEADS
        )
    assert abs(written["rule_redirect"] - written["inbound_1"]) <= MIB // 10, written


@big_body
async def test_an_eas_sendmail_of_a_small_message_binds_every_blob_and_writes_each_once(
    rig_for: RigFor,
) -> None:
    """Under 256 KiB nothing is written by blob I/O: every blob is bound to its INSERT, and the
    probe reads the body and the files once, and a header block for each of the three rows (3 M +
    2 F on 731926d)."""
    rig = await rig_for("eas_sendmail", 1)
    assert rig.client is not None
    raw = photos_message(100 * KIB, photos=2, bcc="dan@remote.example", seed=5)
    with write_set() as writes:
        await _eas_post(rig.client, *_compose_request("SendMail", raw, "small-1"))

    assert len(raw) < 256 * KIB
    with session_scope(rig.world.factory) as session:
        outbound = session.scalars(select(OutboundMessage)).one()
        message, head = len(outbound.mime_blob), len(outbound.mime_head or b"")
        copy = session.scalars(select(Item).where(Item.subject == "Photos")).first()
        assert copy is not None
        files = sum(len(a.content or b"") for a in copy.attachments)
    assert writes.written("outbound_message", "mime_head") == head
    assert len(writes.sizes("item", "mime_head")) == 2
    assert writes.written(*STORE) == message - head + files
    assert writes.written(*STORE, kinds=BOUND) == message - head + files
    assert writes.written(kinds=BLOB_IO) == 0, "bound, every one"
    assert all(writes.written(t, c) == 0 for t, c in COLUMNS)


# -- the operations that write nothing a caller asked for, and the ones that copy ----------------


def reference(item: Item) -> str:
    return encode_item_id(item.mailbox_id, item.mid)


def items_in(world: World, address: str, role: SpecialFolder) -> list[Item]:
    with session_scope(world.factory) as session:
        mailbox = sc.mailbox_of(session, address)
        found = list(
            session.scalars(
                select(Item)
                .join(Folder, Folder.id == Item.folder_id)
                .where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
            )
        )
        session.expunge_all()
        return found


@pytest.mark.parametrize(
    ("size", "photos", "large_files"),
    [(100 * KIB, 8, False), (MIB, 8, False), (MIB, 2, True), (8 * MIB, 8, True)],
)
@big_body
async def test_a_copyitem_writes_a_header_block_and_no_blob(
    size: int, photos: int, large_files: bool, rig_for: RigFor
) -> None:
    """EWS CopyItem: the message and each file once more on 731926d (a blob of 256 KiB or more went
    row to row inside SQLite, a ``copy``; a smaller one was read into Python and bound). Now the
    copy refers to the same body and the same files: it writes the header block, and no byte
    of a blob -- at 8 MiB of photos as at 100 KiB, and always under 0.1 MiB."""
    rig = await rig_for("ews_sendonly", 1)
    assert rig.client is not None
    raw = photos_message(size, photos=photos, to=ALICE, seed=3)
    source = store(rig.world, raw, SpecialFolder.INBOX)
    with session_scope(rig.world.factory) as session:
        row = session.get(Item, source.id)
        assert row is not None
        message = len(row.mime_blob or b"")
        head = len(row.mime_head or b"")
        sizes = [len(a.content or b"") for a in row.attachments]
        counts = dict(session.execute(select(Blob.id, Blob.refs)).tuples().all())
    copy = (
        '<m:CopyItem><m:ToFolderId><t:DistinguishedFolderId Id="sentitems"/></m:ToFolderId>'
        f'<m:ItemIds><t:ItemId Id="{reference(source)}"/></m:ItemIds></m:CopyItem>'
    )
    with write_set() as writes:
        await _ews_post(rig.client, _ews_body(copy))

    large = sum(n for n in sizes if n >= 256 * KIB)
    assert writes.written(*STORE) == 0, writes.describe()
    assert writes.written(kinds=COPY) == 0 and writes.written(kinds=BLOB_IO) == 0
    assert writes.written("item", "mime_head") == head
    assert all(writes.written(t, c) == 0 for t, c in COLUMNS)
    assert writes.written(*STORE) + sum(writes.written(t, c) for t, c in HEADS) <= MIB // 10
    assert (large > 0) == large_files, "a file of 256 KiB or more is large to the store"
    with session_scope(rig.world.factory) as session:
        now = dict(session.execute(select(Blob.id, Blob.refs)).tuples().all())
    assert set(now) == set(counts), "no blob was made"
    assert all(now[blob_id] == counts[blob_id] + 1 for blob_id in counts), "each is held once more"
    if WRITES_TABLE:
        with open(WRITES_TABLE, "a", encoding="utf-8") as out:
            written = {f"{t}.{c}": writes.written(t, c) for t, c in (*COLUMNS, STORE, *HEADS)}
            row_ = {
                "path": f"ews_copyitem:{size}:{photos}",
                "message": message,
                "files": sum(sizes),
            }
            out.write(json.dumps({**row_, "written": written}) + "\n")


@pytest.mark.parametrize("size", [100 * KIB, MIB, 8 * MIB])
@big_body
async def test_a_flag_a_read_mark_a_move_and_a_delete_write_no_blob(
    size: int, rig_for: RigFor
) -> None:
    """The operations that change a message's row and leave its bytes alone ask the database to
    write none of them (on 731926d SQLite read the row to rebuild its record, and rewrote it when
    the record changed size: the harness's WAL growth saw that, not a probe of what the code
    writes; the row holds a header block and numbers now)."""
    rig = await rig_for("ews_sendonly", 1)
    assert rig.client is not None
    item = store(rig.world, photos_message(size, to=ALICE, seed=4), SpecialFolder.INBOX)
    requests = {
        "a follow-up flag": s2b.update_item_xml(item, s2b.FLAGGED),
        "a read mark": s2b.update_item_xml(item, s2b.MARKED_READ),
        "a move": (
            '<m:MoveItem><m:ToFolderId><t:DistinguishedFolderId Id="sentitems"/></m:ToFolderId>'
            f'<m:ItemIds><t:ItemId Id="{reference(item)}"/></m:ItemIds></m:MoveItem>'
        ),
    }
    everything = (*COLUMNS, STORE, *HEADS)
    for name, xml in requests.items():
        with write_set() as writes:
            await _ews_post(rig.client, _ews_body(xml))
        for table, column in everything:
            assert writes.written(table, column) == 0, f"{name}: {table}.{column}"

    (moved,) = items_in(rig.world, ALICE, SpecialFolder.SENT)
    delete = (
        '<m:DeleteItem DeleteType="HardDelete"><m:ItemIds>'
        f'<t:ItemId Id="{reference(moved)}"/></m:ItemIds></m:DeleteItem>'
    )
    with write_set() as writes:
        await _ews_post(rig.client, _ews_body(delete))
    assert sum(writes.written(t, c) for t, c in everything) == 0


@big_body
async def test_the_relays_final_settle_writes_an_empty_value_over_the_message(
    rig_for: RigFor,
) -> None:
    """The relay empties the outbound row once every recipient is settled: one UPDATE that binds an
    empty header block (and ``b""`` in the old column, which is NOT NULL) and drops the reference to
    the body. The probe counts 0 bytes (on 731926d the zeroing of the message's pages that SQLite
    did was not a write of the code's; the body is garbage now, and a reclaim deletes it). At 8 MiB
    of photos, where the bound puts it (at most 0.1 MiB)."""
    rig = await rig_for("eas_sendmail", 8)
    send = await GATED_PATHS["eas_sendmail"](rig)
    await send.run()
    with session_scope(rig.world.factory) as session:
        before = session.scalar(select(func.sum(OutboundMessage.mime_blob.size_sql())))
        rows = session.scalar(select(func.count(OutboundMessage.id)))
        held = session.scalar(select(func.count(OutboundMessage.body_id)))
    assert before and before > 256 * KIB
    assert rows == 2, "the warm-up send and the send"
    assert held == 2

    with write_set() as writes:
        wire = await served_bytes.relay_wire(rig.world.factory, rig.world.read_factory)

    assert len(wire) == 2, "the relay sent them"
    assert writes.sizes("outbound_message", "mime_head") == [0, 0], "one empty value for each"
    assert writes.sizes("outbound_message", "mime_blob") == [0, 0]
    assert writes.written("outbound_message", "mime_head") == 0
    assert writes.written(*STORE) == 0 and writes.written("outbound_message", "mime_blob") == 0
    with session_scope(rig.world.factory) as session:
        after = session.scalar(select(func.sum(OutboundMessage.mime_blob.size_sql())))
        held = session.scalar(select(func.count(OutboundMessage.body_id)))
    assert after == 0 and held == 0


# --------------------------------------------------------------------------- #
# The harness: blob_data is attributed, and the new scenarios are there
# --------------------------------------------------------------------------- #

HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "send1_measure"


def load_harness(name: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """A module of ``scripts/send1_measure`` by its path (the harness imports its parts by bare
    name, and ``server_probe`` reads its output file from the environment as it is imported)."""
    monkeypatch.setenv("SEND1_PROBE_OUT", os.devnull)
    monkeypatch.syspath_prepend(str(HARNESS))
    spec = importlib.util.spec_from_file_location(f"send1_harness_{name}", HARNESS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def window(name: str = "send") -> dict[str, Any]:
    """A window of ``client.py``'s record as ``analyze.window_metrics`` reads one."""
    return {
        "name": name,
        "t0": 100.0,
        "t1": 110.0,
        "t_reply": 105.0,
        "hwm": 300 * MIB,
        "rss0": 100 * MIB,
        "rss1": 120 * MIB,
        "cpu0": 1.0,
        "cpu1": 3.0,
        "wal0": 0,
        "wal1": 107 * MIB,
        "requests": [],
        "relayed": [],
    }


def sql(n: int, **fields: Any) -> dict[str, Any]:
    return {"ev": "sql", "t": 101.0, "n": n, "th": "t", **fields}


def test_the_harness_attributes_blob_data_writes_to_their_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bytes a window wrote, by table: the shared store's ``blob_data`` is a table like the
    others, whether it was written by blob I/O or bound to a statement, and a copy inside SQLite
    (CopyItem) is a write too."""
    analyze = load_harness("analyze", monkeypatch)
    events = [
        sql(int(61.6 * MIB), stmt="blobio blob_data", table="blob_data"),
        *[sql(5 * MIB, stmt="blobio blob_data", table="blob_data") for _ in range(9)],
        sql(3 * MIB, stmt="INSERT INTO blob_data ", table="blob_data"),
        sql(MIB // 2, stmt="UPDATE item SET mime_head=?, mime_len=?", table="item"),
        sql(10 * MIB, stmt="blobio copy attachment", table="attachment"),
    ]

    metrics = analyze.window_metrics(window(), events, [])

    assert metrics["blob_write_by_table_mib"] == {
        "attachment": 10.0,
        "blob_data": 109.6,
        "item": 0.5,
    }
    assert metrics["blob_write_mib"] == 120.1
    assert metrics["blob_writes"].count("blob_data:5.0") == 9
    assert "blob_data:61.6" in metrics["blob_writes"]
    assert "attachment:10.0" in metrics["blob_writes"]
    assert metrics["wal_growth_mib"] == 107.0


def test_the_harness_reads_the_table_of_an_event_from_before_the_probe_recorded_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run of the code before the blob store (4c66b45), or an events file written before the
    table was a field, names the table in the statement: an INSERT, an UPDATE (whose old reading of
    the last word of the statement was a column), blob I/O."""
    analyze = load_harness("analyze", monkeypatch)
    for stmt, table in (
        ("INSERT INTO item ", "item"),
        ("INSERT INTO outbound_message ", "outbound_message"),
        ("UPDATE item SET mime_blob=?, change_number=?, ", "item"),
        ("blobio attachment", "attachment"),
        ("blobio copy attachment", "attachment"),
        ("INSERT OR REPLACE INTO blob_data ", "blob_data"),
        ("", "?"),
    ):
        assert analyze.table_of({"stmt": stmt}) == table, stmt
    assert analyze.table_of({"stmt": "INSERT INTO item ", "table": "blob_data"}) == "blob_data"


def test_the_probe_finds_the_table_a_statement_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = load_harness("server_probe", monkeypatch)
    for statement, table in (
        ("INSERT INTO item (a, b) VALUES (?, ?)", "item"),
        ("UPDATE item SET mime_blob=?, change_number=? WHERE item.id = ?", "item"),
        ('INSERT INTO "blob_data" (data) VALUES (?)', "blob_data"),
        ("INSERT OR IGNORE INTO blob (sha256) VALUES (?)", "blob"),
        ("SELECT * FROM item", None),
        ("DELETE FROM item WHERE id = ?", None),
    ):
        assert probe.written_table(statement) == table, statement


def test_the_new_scenarios_are_in_the_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    """``ews_copyitem``, ``ews_flag`` and ``delete_message`` are scenarios of ``client.py``, are
    seeded by ``seed.py`` and have a label in ``tables.py``; and the harness asks the server only
    for what the code before the blob store answers too (the A/B is made against it)."""
    for name in ("ews_copyitem", "ews_flag", "delete_message"):
        assert f"async def {name}(" in (HARNESS / "client.py").read_text(encoding="utf-8")
        assert name in (HARNESS / "seed.py").read_text(encoding="utf-8")
    tables = load_harness("tables", monkeypatch)
    for name in ("ews_copyitem", "ews_flag", "delete_message"):
        assert name in tables.LABEL
    readme = (HARNESS / "README.md").read_text(encoding="utf-8")
    assert all(name in readme for name in ("ews_copyitem", "ews_flag", "delete_message"))


def test_the_probe_hooks_the_blob_helpers_and_attributes_what_they_write(
    tmp_path: Path,
) -> None:
    """The server's probe (``server_probe._hook_sqlalchemy``), run on the store in a process of its
    own (it patches the dialect for good): a large item stored with blob I/O (its message's body and
    its file, both into ``blob_data``), a bound blob over 64 KiB, an UPDATE that binds one, and a
    CopyItem, each an ``sql`` event with the table the bytes went to. A CopyItem shares the blobs of
    its source: on 731926d it moved them row to row inside SQLite and the probe
    counted that; now nothing it does is an event."""
    script = textwrap.dedent(
        f"""
        import json, random, sys
        sys.path.insert(0, {str(HARNESS)!r})
        import server_probe
        server_probe._hook_sqlalchemy()
        from pyexchangeserver.store import (
            Attachment, SpecialFolder, copy_item, create_db_engine, create_item,
            create_session_factory, create_user, init_schema, session_scope,
        )
        from pyexchangeserver.store.service import folder_by_role
        engine = create_db_engine("sqlite+pysqlite:///" + {str(tmp_path / "probe.db")!r})
        init_schema(engine)
        factory = create_session_factory(engine)
        rng = random.Random(1)

        def message(size):
            # (no blank line: all of it is the body)
            return rng.randbytes(size).replace(b"\\n", b"x")

        with session_scope(factory) as session:
            user = create_user(session, "alice@example.com", "pw", display_name="Alice")
            session.flush()
            mailbox = user.mailbox.id
        with session_scope(factory) as session:
            inbox = folder_by_role(session, mailbox, SpecialFolder.INBOX)
            big = create_item(
                session, folder=inbox, subject="big", mime_blob=message(300_000),
                attachments=[Attachment(name="f", content=rng.randbytes(300_000), size=300_000)],
            )
            small = create_item(session, folder=inbox, subject="bound", mime_blob=message(100_000))
            session.flush()
            small.mime_blob = message(110_000)
            small.conversation_index = rng.randbytes(120_000)
            session.flush()
            copy_item(session, big, folder_by_role(session, mailbox, SpecialFolder.DRAFTS))
        events = [e for e in server_probe._events if e["ev"] == "sql"]
        print(json.dumps([[e["table"], e["n"], e["stmt"]] for e in events]))
        """
    )
    env = {**os.environ, "SEND1_PROBE_OUT": os.devnull}
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=300
    )
    assert done.returncode == 0, done.stderr[-2000:]
    events = json.loads(done.stdout.strip().splitlines()[-1])
    by_stmt = [(table, n, stmt.split()[0:2]) for table, n, stmt in events]
    assert by_stmt.count(("blob_data", 300_000, ["blobio", "blob_data"])) == 2, (
        "the message's body and its file go into the store by blob I/O"
    )
    assert any(t == "blob_data" and n == 100_000 and s[0] == "INSERT" for t, n, s in by_stmt)
    assert any(t == "blob_data" and n == 110_000 and s[0] == "INSERT" for t, n, s in by_stmt)
    assert any(t == "item" and n == 120_000 and s[0] == "UPDATE" for t, n, s in by_stmt), (
        "an UPDATE is attributed to its table, not to the last word of its text"
    )
    assert len(by_stmt) == 5, "and a CopyItem moves no blob, row to row or otherwise"
    assert not [s for _t, _n, s in by_stmt if s[:2] == ["blobio", "copy"]]
