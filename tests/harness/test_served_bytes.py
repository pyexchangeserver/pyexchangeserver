"""The served-bytes dump (``tests/support/served_bytes.py``) tests
itself.

The dump is what the blob store's changes are judged by: a reader that joins a message from its
parts wrongly must show here. So it is checked against a real world, with the answers of the server
compared to the bytes the rows hold (the dump of a stored message says what was stored, in every
channel), and for its power to see: a changed byte of a message, of a file, or of the first 4 KiB
changes the dump of the channels that serve it. These are not failing-first tests: the helper is
new.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import aiosmtplib
import dkim
import pytest
from sqlalchemy import select

import one_reading_scenarios as sc
import served_bytes
import shared_store_scenarios as s2b
from pyexchangeserver import compose
from pyexchangeserver.store import Item, OutboundMessage, SpecialFolder, session_scope
from served_bytes import blob, dump_served, relay_wire, without_signature_values


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sc.Env]:
    with sc.scenario_world(tmp_path, monkeypatch) as (made, _logs):
        yield made


def stored_of(env: sc.Env, subject: str) -> tuple[bytes, list[bytes]]:
    """The MIME of the item with this subject and the content of its files, as the rows hold
    them."""
    with session_scope(env.factory) as session:
        item = session.scalars(select(Item).where(Item.subject == subject)).first()
        assert item is not None
        return item.mime_blob or b"", [
            a.content or b"" for a in sorted(item.attachments, key=lambda a: a.attach_number)
        ]


def entries(dump: dict[str, Any], channel: str, address: str, folder: str) -> list[dict[str, Any]]:
    return dump[channel][address][folder]


# --------------------------------------------------------------------------- #
# What it covers
# --------------------------------------------------------------------------- #


async def test_the_dump_says_what_was_stored_in_every_channel(env: sc.Env) -> None:
    """A message with three files, stored: EWS serves its MIME, its size and its fields and each
    file; EAS serves it as a Type 4 body in a Sync and in a Fetch, and each file by its reference;
    the web serves each file and shows the head of the message. All of it is what the rows hold."""
    raw = sc.photos(count=3, each=3_000, bcc=sc.DAN, subject="Three photos")
    sc.store(env, raw, SpecialFolder.INBOX)
    mime, files = stored_of(env, "Three photos")
    assert mime == raw

    dump = await dump_served(env.factory, env.read_factory)

    assert set(dump) == {"ews", "eas", "web"}
    (ews,) = entries(dump, "ews", sc.ALICE, "inbox")
    assert ews["MimeContent"] == {"charset": "UTF-8", "bytes": blob(mime)}
    assert ews["Size"] == str(len(mime))
    assert ews["Importance"] == "Normal" and ews["Sensitivity"] == "Normal"
    assert ews["InternetMessageId"] == "<shape-1@example.com>"
    assert [name for name, _ in ews["InternetMessageHeaders"]][:4] == [
        "From",
        "To",
        "Bcc",
        "Subject",
    ]
    assert [a["content"] for a in ews["attachments"]] == [blob(f) for f in files]
    assert [a["Name"] for a in ews["attachments"]] == ["p0.jpg", "p1.jpg", "p2.jpg"]

    (eas,) = entries(dump, "eas", sc.ALICE, "inbox")
    body = dict(eas["sync"])["AirSyncBase:Body"]
    assert dict(body)["AirSyncBase:Type"] == "4"
    assert dict(body)["AirSyncBase:Data"] == {"as": "string", "bytes": blob(mime)}
    assert dict(body)["AirSyncBase:EstimatedDataSize"] == str(len(mime))
    assert eas["fetch"] == "as the Sync"
    assert [dict(f)["ItemOperations:Data"]["decoded"] for f in eas["files"]] == [
        blob(f) for f in files
    ]
    assert [dict(f)["AirSyncBase:ContentType"] for f in eas["files"]] == ["image/jpeg"] * 3
    assert eas["sync_mime_support_1"] is not None
    assert "AirSyncBase:Data" not in dict(eas["sync_mime_support_1"]), (
        "MIMESupport 1 sends MIME for S/MIME mail only"
    )

    (web,) = entries(dump, "web", sc.ALICE, "inbox")
    assert web["head"] == blob(mime), "a message under 16 KiB is its own head"
    assert [f["status"] for f in web["files"]] == [200, 200, 200, 404]
    assert [f["bytes"] for f in web["files"][:3]] == [blob(f) for f in files]
    assert all("attachment" in f["disposition"] for f in web["files"][:3])
    assert web["vouched"] is False


async def test_a_message_is_served_by_its_folder_and_its_owner(env: sc.Env) -> None:
    sc.store(env, sc.note(), SpecialFolder.INBOX)
    sc.store(env, sc.note(bcc=sc.DAN), SpecialFolder.DRAFTS, sc.BOB)

    dump = await dump_served(env.factory, env.read_factory)

    for channel in ("ews", "eas", "web"):
        assert list(dump[channel]) == [sc.ALICE, sc.BOB], channel
        assert list(dump[channel][sc.ALICE]) == ["inbox"], channel
        assert list(dump[channel][sc.BOB]) == ["drafts"], channel


async def test_a_signed_message_is_sent_as_mime_to_a_phone_that_asks_for_smime_only(
    env: sc.Env,
) -> None:
    """``_is_smime`` reads the first 4 KiB of the stored message: the dump of MIMESupport 1 holds
    the MIME of a signed message and none of a plain one."""
    sc.store(env, s2b.signed_message(), SpecialFolder.INBOX)
    sc.store(env, sc.note(), SpecialFolder.INBOX)

    dump = await dump_served(env.factory, env.read_factory, channels=["eas"])

    signed, plain = sorted(entries(dump, "eas", sc.ALICE, "inbox"), key=lambda e: e["subject"])
    assert plain["subject"] == "Hello"
    assert "AirSyncBase:Data" not in dict(plain["sync_mime_support_1"])
    assert "AirSyncBase:Data" in dict(signed["sync_mime_support_1"])


async def test_a_message_our_authentication_results_vouches_for_is_vouched_for(env: sc.Env) -> None:
    sc.store(env, s2b.vouched_message(), SpecialFolder.INBOX)
    sc.store(env, sc.note(), SpecialFolder.INBOX)

    dump = await dump_served(env.factory, env.read_factory, channels=["web"])

    plain, vouched = sorted(entries(dump, "web", sc.ALICE, "inbox"), key=lambda e: e["subject"])
    assert vouched["subject"] == "Vouched for" and vouched["vouched"] is True
    assert plain["subject"] == "Hello" and plain["vouched"] is False
    assert vouched["head"][0] > 400, "the head is the stamped header block and what follows"


async def test_a_tnef_message_is_served_expanded_and_the_dump_says_so(env: sc.Env) -> None:
    """``compose.served_mime``: a winmail.dat is served as the message its files make, not as the
    stored bytes. The dump holds what is served."""
    result = await sc.inbound(env, sc.winmail())
    assert result["answer"][-1] == "250 Message accepted for delivery"
    with session_scope(env.factory) as session:
        item = session.scalars(
            select(Item).where(Item.mailbox_id == sc.mailbox_of(session, sc.BOB).id)
        ).first()
        assert item is not None
        stored = item.mime_blob or b""
        served = compose.served_mime(item) or b""
        subject = item.subject
    assert served != stored

    dump = await dump_served(env.factory, env.read_factory, channels=["ews", "eas"])

    (ews,) = [e for e in entries(dump, "ews", sc.BOB, "inbox") if e["subject"] == subject]
    assert ews["MimeContent"]["bytes"] == blob(served)
    assert ews["Size"] == str(len(served))
    (eas,) = [e for e in entries(dump, "eas", sc.BOB, "inbox") if e["subject"] == subject]
    assert dict(dict(eas["sync"])["AirSyncBase:Body"])["AirSyncBase:Data"]["bytes"] == blob(served)


async def test_a_message_over_16_kib_has_a_head_of_16_kib(env: sc.Env) -> None:
    raw = sc.photos(count=2, each=20_000, subject="Long")
    sc.store(env, raw, SpecialFolder.INBOX)

    dump = await dump_served(env.factory, env.read_factory, channels=["web"])

    (web,) = entries(dump, "web", sc.ALICE, "inbox")
    assert web["head"] == blob(raw[:16_384])


# --------------------------------------------------------------------------- #
# What it sees
# --------------------------------------------------------------------------- #


def change(env: sc.Env, subject: str, mutate: Any) -> None:
    with session_scope(env.factory) as session:
        item = session.scalars(select(Item).where(Item.subject == subject)).one()
        mutate(item)


def flip(data: bytes, at: int) -> bytes:
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1 :]


def channels_that_differ(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    return {channel for channel in before if before[channel] != after[channel]}


@pytest.mark.parametrize(
    ("what", "mutate", "differs"),
    [
        (
            "a byte of the message in its first 16 KiB",
            lambda item: setattr(item, "mime_blob", flip(item.mime_blob, 100)),
            {"ews", "eas", "web"},
        ),
        (
            "a byte of the message past its first 16 KiB",
            lambda item: setattr(item, "mime_blob", flip(item.mime_blob, 30_000)),
            {"ews", "eas"},
        ),
        (
            "a byte of a file",
            lambda item: setattr(
                item.attachments[1], "content", flip(item.attachments[1].content, 50)
            ),
            {"ews", "eas", "web"},
        ),
        (
            "a byte appended to the message",
            lambda item: setattr(item, "mime_blob", item.mime_blob + b"\r\n"),
            {"ews", "eas"},
        ),
    ],
)
async def test_a_changed_byte_changes_the_dump_of_the_channels_that_serve_it(
    env: sc.Env, what: str, mutate: Any, differs: set[str]
) -> None:
    """A message of 80 KB with two files, one byte changed in the rows: the channels that serve
    that byte show it (the web shows a message's first 16 KiB and each of its files)."""
    sc.store(env, sc.photos(count=2, each=30_000, subject="Mutant"), SpecialFolder.INBOX)
    before = await dump_served(env.factory, env.read_factory)
    assert before == await dump_served(env.factory, env.read_factory), "the dump is repeatable"

    change(env, "Mutant", mutate)
    after = await dump_served(env.factory, env.read_factory)

    assert channels_that_differ(before, after) == differs, what
    assert served_bytes.digest(before) != served_bytes.digest(after)


async def test_the_first_4_kib_decide_whether_a_message_is_smime(env: sc.Env) -> None:
    """MIMESupport 1 answers with the MIME when the stored message says it is signed in its first
    4 KiB: the dump of that answer changes when the message becomes one."""
    sc.store(env, sc.photos(count=1, each=8_000, subject="Plain"), SpecialFolder.INBOX)
    before = await dump_served(env.factory, env.read_factory, channels=["eas"])

    def sign(item: Item) -> None:
        mime = item.mime_blob or b""
        item.mime_blob = mime.replace(
            b'Content-Type: multipart/mixed; boundary="B0"',
            b'Content-Type: multipart/signed; boundary="B0"; '
            b'protocol="application/pkcs7-signature"',
            1,
        )

    change(env, "Plain", sign)
    after = await dump_served(env.factory, env.read_factory, channels=["eas"])

    (was,) = entries(before, "eas", sc.ALICE, "inbox")
    (now,) = entries(after, "eas", sc.ALICE, "inbox")
    assert "AirSyncBase:Data" not in dict(was["sync_mime_support_1"])
    assert "AirSyncBase:Data" in dict(now["sync_mime_support_1"])


async def test_the_dump_does_not_depend_on_the_order_the_rows_were_made_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two worlds with the same messages stored in the other order serve the same: the entries are
    in the order of what they say, not of the row ids a client never sees."""
    first = sc.photos(count=1, each=3_000, subject="One", seed=1)
    second = sc.photos(count=2, each=2_000, subject="Two", seed=2)
    dumps = []
    for number, order in enumerate(([first, second], [second, first])):
        (tmp_path / str(number)).mkdir()
        with sc.scenario_world(tmp_path / str(number), monkeypatch) as (made, _logs):
            for raw in order:
                sc.store(made, raw, SpecialFolder.INBOX)
            dumps.append(await dump_served(made.factory, made.read_factory))

    assert dumps[0] == dumps[1]
    assert [e["subject"] for e in entries(dumps[0], "ews", sc.ALICE, "inbox")] == ["One", "Two"]


async def test_a_message_that_cannot_be_served_is_an_entry_that_says_so(env: sc.Env) -> None:
    """A wrong password is a 401 for every request: the dump holds the errors (a digest of a world
    includes them), and does not stop."""
    sc.store(env, sc.note(), SpecialFolder.INBOX)

    dump = await dump_served(
        env.factory, env.read_factory, password="not-the-password", channels=["ews", "eas"]
    )

    (ews,) = entries(dump, "ews", sc.ALICE, "inbox")
    assert ews["error"].startswith("HTTP 401")
    (eas,) = entries(dump, "eas", sc.ALICE, "inbox")
    assert "error" in eas
    assert served_bytes.digest(dump) != served_bytes.digest(
        await dump_served(env.factory, env.read_factory, channels=["ews", "eas"])
    )


async def test_channels_can_be_left_out(env: sc.Env) -> None:
    sc.store(env, sc.note(), SpecialFolder.INBOX)

    dump = await dump_served(env.factory, env.read_factory, channels=["ews"])

    assert list(dump) == ["ews"]
    assert await dump_served(env.factory, env.read_factory, channels=[]) == {}


def test_a_digest_is_the_one_the_scenarios_make() -> None:
    sample = {"b": [1, 2, {"c": "d"}], "a": None}
    assert served_bytes.digest(sample) == sc.digest(sample)
    assert served_bytes.sha(b"x") == hashlib.sha256(b"x").hexdigest()[:20] == sc._sha(b"x")  # noqa: SLF001
    assert blob(b"x") == [1, served_bytes.sha(b"x")] and blob(None) is None


# --------------------------------------------------------------------------- #
# The signatures: values blanked, everything else as it is
# --------------------------------------------------------------------------- #


def signed(raw: bytes = b"From: a@example.com\r\nSubject: s\r\n\r\nBody\r\n") -> bytes:
    key = served_bytes.dkim_keys().pem
    return dkim.sign(raw, b"sel", b"example.com", key) + raw


def test_the_values_of_a_signature_are_blanked_and_nothing_else() -> None:
    message = signed()
    blanked = without_signature_values(message)

    assert blanked != message and len(blanked) != len(message)
    head, _, body = blanked.partition(b"\r\n\r\n")
    assert body == b"Body\r\n"
    header = head.split(b"\r\nFrom:")[0]
    assert b"b=<blanked>" in header and b"t=<blanked>" in header
    assert b"bh=" in header and b"bh=<blanked>" not in header, "the hash of the body stays"
    assert b"; d=example.com" in header and b"s=sel" in header
    assert head.endswith(b"\r\nFrom: a@example.com\r\nSubject: s")
    # a second signature of the same message differs only in the values that were blanked
    again = without_signature_values(signed())
    assert again == blanked


def test_a_message_with_no_signature_is_returned_as_it_is() -> None:
    for message in (
        b"",
        b"From: a@b\r\n\r\nbody\r\n",
        b"From: a@b\nSubject: s\n\nbody b=1; t=2\n",
        b"no headers at all",
        b"From: a@b\r\nX-Note: b=1; t=2\r\n\r\nDKIM-Signature: b=1; t=2\r\n",
    ):
        assert without_signature_values(message) == message


def test_arc_headers_and_folded_values_are_blanked_where_they_start_and_end() -> None:
    message = (
        b"ARC-Seal: i=1; a=rsa-sha256; t=1761000000; cv=none; d=example.com; s=sel;\r\n"
        b"\tb=AAAA\r\n BBBB\r\n\tCCCC\r\n"
        b"ARC-Message-Signature: i=1; a=rsa-sha256; c=relaxed/relaxed; d=example.com; s=sel;\r\n"
        b"\tt=1761000000; h=from:to; bh=HASH=; b=ZZZZ\r\n"
        b"Subject: kept b=1\r\n\r\nbody\r\n"
    )

    assert without_signature_values(message) == (
        b"ARC-Seal: i=1; a=rsa-sha256; t=<blanked>; cv=none; d=example.com; s=sel;\r\n"
        b"\tb=<blanked>\r\n"
        b"ARC-Message-Signature: i=1; a=rsa-sha256; c=relaxed/relaxed; d=example.com; s=sel;\r\n"
        b"\tt=<blanked>; h=from:to; bh=HASH=; b=<blanked>\r\n"
        b"Subject: kept b=1\r\n\r\nbody\r\n"
    )


# --------------------------------------------------------------------------- #
# The relay's message at a peer
# --------------------------------------------------------------------------- #


async def test_the_peer_keeps_what_it_is_sent_with_its_dots_and_its_envelope() -> None:
    message = b"From: a@example.com\r\nSubject: dots\r\n\r\n.one\r\n..two\r\n.\r\nthree\r\n"
    async with served_bytes.Peer() as peer:
        client = aiosmtplib.SMTP(hostname="127.0.0.1", port=peer.port, start_tls=False)
        await client.connect()
        await client.sendmail("a@example.com", ["b@remote.example", "c@remote.example"], message)
        await client.quit()

    (received,) = peer.received
    assert received.mail_from == "a@example.com"
    assert received.recipients == ("b@remote.example", "c@remote.example")
    assert received.wire == message


async def sent_world(env: sc.Env, **kw: Any) -> None:
    """A message queued by an EAS SendMail (to Carol and Bob, a Bcc to Dan)."""
    await sc.eas_sendmail(env, sc.photos(count=2, each=4_000, bcc=sc.DAN, **kw))
    assert env.client is not None
    await env.client.close()
    env.client = None


async def test_the_relay_wire_has_a_dkim_signature_that_verifies_and_settles_the_queue(
    env: sc.Env,
) -> None:
    await sent_world(env)

    wire = await relay_wire(env.factory, env.read_factory)

    (message,) = wire
    assert message["mail_from"] == sc.ALICE
    assert message["recipients"] == [sc.CAROL, sc.DAN], "the Bcc recipient is in the envelope"
    assert message["dkim"] is True and message["arc"] is None
    assert message["headers"][0] == "DKIM-Signature" and "Bcc" not in message["headers"]
    queue = s2b.queue_after_the_relay(env)
    assert [q["state"] for q in queue] == ["sent"]
    assert queue[0]["mime"] == blob(b""), "the settled row holds no message"
    assert await relay_wire(env.factory, env.read_factory) == [], "and a second pass sends nothing"


async def test_the_message_is_the_same_streamed_in_pieces_and_read_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The relay reads a large message in pieces and a small one whole; the dump forces the
    pieces (``stream``) or not: the same message goes out, and its DKIM verifies either way."""
    digests = []
    for number, stream in enumerate((True, False)):
        (tmp_path / str(number)).mkdir()
        with sc.scenario_world(tmp_path / str(number), monkeypatch) as (made, _logs):
            await sent_world(made)
            digests.append(await relay_wire(made.factory, made.read_factory, stream=stream))

    assert digests[0] == digests[1]
    assert digests[0][0]["dkim"] is True


async def test_an_arc_set_is_verified_and_a_broken_one_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rule's redirect is ARC-sealed: the set validates (``cv=pass``). When the queued message is
    changed after it was sealed the chain fails, and the dump says so."""
    (tmp_path / "ok").mkdir()
    async with s2b.played("rule_redirect_arc", "a plain note", tmp_path / "ok", monkeypatch) as run:
        ok = await relay_wire(run.env.factory, run.env.read_factory, config=run.outcome.config)
    (tmp_path / "broken").mkdir()
    async with s2b.played(
        "rule_redirect_arc", "a plain note", tmp_path / "broken", monkeypatch
    ) as run:
        with session_scope(run.env.factory) as session:
            row = session.scalars(select(OutboundMessage)).one()
            row.mime_blob = row.mime_blob.replace(b"Hello, Bob.", b"Hello, Eve.")
        broken = await relay_wire(run.env.factory, run.env.read_factory, config=run.outcome.config)

    assert ok[0]["arc"] == {"cv": "pass", "reason": "success"}
    assert broken[0]["arc"]["cv"] == "fail"
    assert ok[0]["wire"] != broken[0]["wire"]


async def test_a_message_the_relay_cannot_sign_is_in_the_queue_after_it_and_not_in_the_wire(
    env: sc.Env,
) -> None:
    """What the relay does with a message it cannot sign (it fails the row, and nothing reaches the
    peer) is a fact of the dump, not a crash of it."""
    await sent_world(env)
    with session_scope(env.factory) as session:
        session.scalars(select(OutboundMessage)).one().mime_blob = b"not a message at all"

    wire = await relay_wire(env.factory, env.read_factory)

    assert wire == []
    (row,) = s2b.queue_after_the_relay(env)
    assert row["state"] == "failed" and row["attempts"] == 1
    assert row["last_error"].startswith("signing failed")
    assert set(row["recipients"]) == {sc.CAROL, sc.DAN}


def test_a_key_is_made_once_per_process() -> None:
    assert served_bytes.dkim_keys() is served_bytes.dkim_keys()
