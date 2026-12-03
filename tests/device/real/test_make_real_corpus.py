"""Unit tests of the real-corpus generator: the sanitiser, the fixtures it derives, the leak gate.

These use invented "personal" strings (``Zelda Quill``, ``zq@private-corp.example``): the real
captures are never needed by the suite. The committed transcripts themselves are checked by
``test_real_corpus_leak.py`` and ``test_replay_real.py``.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from pyexchangeserver.eas.wbxml import Element, encode
from pyexchangeserver.trafficcapture import eas_to_xml
from replay import leakcheck, make_real_corpus
from replay.make_real_corpus import (
    SEQUENCES,
    LeakError,
    Sequence,
    drop_unknown_refs,
    fixtures_of_add,
    gate,
    rebase_ews,
    write_all,
)
from replay.sanitise import OWN_MAILBOX, Sanitiser
from replay.transcript import discover

REAL_DIR = Path(__file__).parent / "corpus_real"

CAPTURED = "owner@private-corp.example"
SECRETS = ("Zelda Quill", "zq@private-corp.example", "Quarterly Dragonfruit Review", "Mothballs")


def _ews_record(request: str, response: str, ts: str = "2026-10-14T00:00:01.000+00:00") -> Any:
    return {
        "v": 1,
        "ts": ts,
        "mailbox": CAPTURED,
        "proto": "EWS",
        "method": "POST",
        "path": "/EWS/Exchange.asmx",
        "query": "",
        "status": 200,
        "duration_ms": 12,
        "user_agent": "AppleExchangeWebServices/844 ExchangeSync",
        "ews": {"ops": ["GetItem"], "request_server_version": "Exchange2007_SP1"},
        "request_headers": {"User-Agent": "x", "Authorization": "Basic c2VjcmV0", "Cookie": "a=b"},
        "response_headers": {"Set-Cookie": "k=v"},
        "streamed": False,
        "request": {"size": len(request), "text": request},
        "response": {"size": len(response), "text": response},
    }


_NS = (
    'xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages" '
    'xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types"'
)
REQUEST = (
    f'<?xml version="1.0"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" '
    f'{_NS}><soap:Body><m:GetItem><m:ItemIds><t:ItemId Id="RAWID1"/></m:ItemIds></m:GetItem>'
    "</soap:Body></soap:Envelope>"
)
RESPONSE = (
    f'<?xml version="1.0"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" '
    f"{_NS}><soap:Body><m:GetItemResponse><m:ResponseMessages>"
    '<m:GetItemResponseMessage ResponseClass="Success"><m:ResponseCode>NoError</m:ResponseCode>'
    '<m:Items><t:Message><t:ItemId Id="RAWID1" ChangeKey="RAWCK1"/>'
    "<t:Subject>Quarterly Dragonfruit Review</t:Subject><t:IsRead>false</t:IsRead>"
    "<t:From><t:Mailbox><t:Name>Zelda Quill</t:Name>"
    "<t:EmailAddress>zq@private-corp.example</t:EmailAddress></t:Mailbox></t:From>"
    "</t:Message></m:Items></m:GetItemResponseMessage></m:ResponseMessages></m:GetItemResponse>"
    "</soap:Body></soap:Envelope>"
)


def test_an_ews_record_loses_its_content_but_keeps_its_structure() -> None:
    sanitiser = Sanitiser(CAPTURED)
    out = sanitiser.record(_ews_record(REQUEST, RESPONSE))
    text = json.dumps(out)
    for secret in SECRETS + ("RAWID1", "RAWCK1", "private-corp", "c2VjcmV0"):
        assert secret not in text
    assert out["mailbox"] == OWN_MAILBOX
    assert out["request_headers"] == {"User-Agent": "x"}, "credentials and cookies are dropped"
    assert out["response_headers"] == {} and out["ts"] == "" and out["duration_ms"] == 0
    reply = out["response"]["text"]
    assert "<m:ResponseCode>NoError</m:ResponseCode>" in reply
    assert "<t:IsRead>false</t:IsRead>" in reply
    assert "Person 1" in reply and "user1@example.test" in reply and "Subject 1" in reply
    assert out["request"]["text"].count("ID00001") == 1, "ids are renumbered, consistently"
    assert reply.count("ID00001") == 1
    assert {"Zelda Quill", "zq@private-corp.example", "RAWID1"} <= sanitiser.originals


def test_one_original_is_one_placeholder_everywhere() -> None:
    sanitiser = Sanitiser(CAPTURED)
    first = sanitiser.record(_ews_record(REQUEST, RESPONSE))
    second = sanitiser.record(_ews_record(REQUEST, RESPONSE))
    assert first["response"]["text"] == second["response"]["text"]


def _eas_query(device: str = "RAWDEVICE0123456789") -> str:
    return f"Cmd=Sync&User=zq%40private-corp.example&DeviceId={device}&DeviceType=iPhone"


def test_an_eas_query_header_and_body_are_normalised() -> None:
    sanitiser = Sanitiser(CAPTURED)
    tree = Element("AirSync", "Sync")
    collections = tree.add(Element("AirSync", "Collections"))
    collection = collections.add(Element("AirSync", "Collection"))
    collection.add(Element("AirSync", "SyncKey", text="abc123.7"))
    collection.add(Element("AirSync", "CollectionId", text="2"))
    commands = collection.add(Element("AirSync", "Commands"))
    add = commands.add(Element("AirSync", "Add"))
    add.add(Element("AirSync", "ServerId", text="2:9"))
    data = add.add(Element("AirSync", "ApplicationData"))
    data.add(Element("Email", "Subject", text="Quarterly Dragonfruit Review"))
    data.add(Element("Email", "From", text='"Zelda Quill" <zq@private-corp.example>'))
    data.add(Element("Email", "Read", text="0"))
    flag = data.add(Element("Email", "Flag"))
    flag.add(Element("Email", "Status", text="2"))
    body = data.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="meet at Mothballs HQ"))
    wire = encode(tree)
    record = {
        "v": 1,
        "ts": "x",
        "mailbox": CAPTURED,
        "proto": "EAS",
        "method": "POST",
        "path": "/Microsoft-Server-ActiveSync",
        "query": _eas_query(),
        "status": 200,
        "duration_ms": 1,
        "user_agent": "Apple-iPhone17C2/2401.446",
        "eas": {"cmd": "Sync", "device_id": "RAWDEVICE0123456789", "device_type": "iPhone"},
        "request_headers": {"X-MS-PolicyKey": "4242424242", "MS-ASProtocolVersion": "16.1"},
        "response_headers": {},
        "streamed": False,
        "request": {"size": 0},
        "response": {
            "size": len(wire),
            "wbxml_b64": base64.b64encode(wire).decode(),
            "xml": eas_to_xml(tree)[0],
        },
    }
    out = sanitiser.record(record)
    dumped = json.dumps(out)
    for secret in SECRETS + ("RAWDEVICE", "4242424242", "abc123"):
        assert secret not in dumped
    assert "DeviceId=PYXDEVICE0001" in out["query"] and "User=" + OWN_MAILBOX in out["query"]
    assert out["request_headers"]["X-MS-PolicyKey"] == "0"
    assert out["eas"]["device_id"] == "PYXDEVICE0001"
    xml = out["response"]["xml"]
    assert "<Email:Read>0</Email:Read>" in xml and "Flag" not in xml
    assert sanitiser.flags_dropped == 1
    assert "Subject 1" in xml and "Body 1" in xml and "user1@example.test" in xml
    assert "<AirSync:SyncKey>SK00001</AirSync:SyncKey>" in xml


def test_the_captured_identity_is_mapped_in_every_shape() -> None:
    sanitiser = Sanitiser(CAPTURED)
    shapes = {
        "Owner@Private-Corp.Example": OWN_MAILBOX,
        "https://MAIL.private-corp.example/EWS/x?User=owner%40private-corp.example": (
            "https://MAIL.example.org/EWS/x?User=user-a%40example.org"
        ),
        "autodiscover.private-corp.example": "autodiscover.example.org",
    }
    for raw, expected in shapes.items():
        assert sanitiser.scrub(raw) == expected
    assert sanitiser.scrub("an ownership of nothing") == "an ownership of nothing"
    assert sanitiser.address(" OWNER@private-corp.example ") == OWN_MAILBOX
    assert Sanitiser().scrub(CAPTURED) == CAPTURED, "nothing captured: nothing to map"


def test_identity_tokens_and_hosts_are_found_in_the_capture() -> None:
    capture = {
        "2026-10-14": [_ews_record(REQUEST + "https://Mail.private-corp.example/x", RESPONSE)]
    }
    assert make_real_corpus.captured_mailbox(capture) == CAPTURED
    hosts = make_real_corpus.captured_hosts(capture, CAPTURED)
    assert "mail.private-corp.example" in hosts
    tokens = make_real_corpus.identity_tokens(CAPTURED, hosts)
    assert {CAPTURED, "owner", "private-corp.example", "private-corp"} <= tokens


def test_a_directory_naming_two_mailboxes_needs_a_choice(tmp_path: Path) -> None:
    for who in ("one@a.example", "two@b.example"):
        record = json.dumps({"mailbox": who, "ts": "2026-10-14T00:00:00"})
        (tmp_path / f"{who}.2026-10-14.jsonl").write_text(record + "\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="--mailbox"):
        make_real_corpus.load_capture(tmp_path)
    chosen = make_real_corpus.load_capture(tmp_path, "TWO@b.example")
    assert [r["mailbox"] for r in chosen["2026-10-14"]] == ["two@b.example"]


def test_the_leak_gate_refuses_a_file_that_still_holds_a_forbidden_token() -> None:
    forbidden = {"dragonfruit", "zq@private-corp.example"}
    clean = [json.dumps({"mailbox": OWN_MAILBOX, "note": "Subject 1 and user1@example.test"})]
    gate({"clean.jsonl": clean}, forbidden)  # no exception
    dirty = [json.dumps({"mailbox": OWN_MAILBOX, "note": "re: Dragonfruit launch"})]
    with pytest.raises(LeakError, match="nothing written"):
        gate({"dirty.jsonl": dirty}, forbidden)


def _fake_sequence() -> Sequence:
    return Sequence(
        name="real_fake",
        date="2026-10-14",
        t0="00:00:00",
        t1="00:00:59",
        client="test",
        description="test",
        mirrors="test",
        pick=lambda r: r.get("proto") == "EWS",
    )


def test_write_all_writes_clean_files_stable_hashes_and_never_the_raw_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = {"2026-10-14": [_ews_record(REQUEST, RESPONSE)]}
    monkeypatch.setattr(make_real_corpus, "SEQUENCES", (_fake_sequence(),))
    first = tmp_path / "one"
    hashes_file = tmp_path / "private" / "hashes.json"
    hashes_file.parent.mkdir()
    write_all(capture, first, hashes_path=hashes_file)
    written = (first / "real_fake.jsonl").read_text("utf-8")
    hashes_text = hashes_file.read_text("utf-8")
    assert not (first / "forbidden-hashes.json").exists(), "the list never goes next to the files"
    for secret in SECRETS:
        assert secret not in written and secret not in hashes_text
    salt, hashes = leakcheck.load_hashes(hashes_file)
    assert leakcheck.leaked(leakcheck.tokens_of_file(first / "real_fake.jsonl"), salt, hashes) == []
    planted = leakcheck.tokens_of_text("Dragonfruit")
    assert planted & leakcheck.tokens_of_text("Quarterly Dragonfruit Review")
    assert {leakcheck.hash_token(t, salt) for t in planted} & hashes, "the list knows the raw words"
    # a second run into the same directory reuses the salt: the files do not change
    write_all(capture, first, hashes_path=hashes_file)
    assert (first / "real_fake.jsonl").read_text("utf-8") == written
    assert hashes_file.read_text("utf-8") == hashes_text
    assert CAPTURED not in written and "private-corp" not in written
    identity = {"private-corp.example", CAPTURED, "owner", "private-corp"}
    assert {leakcheck.hash_token(t, salt) for t in identity} <= hashes, "the identity is forbidden"


def _add(ns_tag: str, **fields: str) -> Element:
    add = Element("AirSync", "Add")
    add.add(Element("AirSync", "ServerId", text="2:1"))
    data = add.add(Element("AirSync", "ApplicationData"))
    for name, value in fields.items():
        namespace, tag = name.split("__")
        data.add(Element(namespace, tag, text=value))
    return add


def test_fixtures_are_derived_from_what_a_sync_added() -> None:
    mail = fixtures_of_add(
        _add(
            "mail",
            Email__Subject="Subject 1",
            Email__From="Person 1 <user1@example.test>",
            Email__DateReceived="2026-10-13T21:02:15.000Z",
            Email__Read="1",
            Email__MessageClass="IPM.Note",
        ),
        {},
    )
    assert mail is not None
    assert mail["kind"] == "mail" and mail["read"] is True
    assert mail["date"] == "Tue, 13 Oct 2026 21:02:15 +0000"
    reply = fixtures_of_add(
        _add(
            "reply",
            Email__Subject="Subject 2",
            Email__From="Person 1 <user1@example.test>",
            Email__DateReceived="2026-10-13T21:02:15.000Z",
            Email__MessageClass="IPM.Schedule.Meeting.Resp.Neg",
        ),
        {},
    )
    assert reply is not None and reply["method"] == "REPLY" and reply["partstat"] == "DECLINED"
    event = fixtures_of_add(
        _add(
            "event",
            Calendar__Subject="Subject 3",
            Calendar__StartTime="2026-10-20T10:00:00.000Z",
            Calendar__EndTime="2026-10-20T11:00:00.000Z",
            Calendar__UID="uid-1@example.test",
        ),
        {},
    )
    assert event is not None and event["start"] == "20261020T100000Z"
    placement = fixtures_of_add(
        _add("event", Calendar__UID="uid-1@example.test", Calendar__Subject="Subject 3"),
        {"uid-1@example.test": {}},
    )
    assert placement == {"kind": "placement", "uid": "uid-1@example.test"}


def test_requests_that_depend_on_unseen_state_are_dropped_and_stale_states_rebased() -> None:
    def record(request: str, response: str) -> Any:
        return _ews_record(request, response)

    known = record("<r/>", '<x Id="ID00001"/>')
    needs_known = record('<r Id="ID00001"/>', "<x/>")
    needs_unknown = record('<r Id="ID00099"/>', '<x Id="ID00098"/>')
    needs_unknown_answer = record('<r Id="ID00098"/>', "<x/>")
    kept = drop_unknown_refs([known, needs_known, needs_unknown, needs_unknown_answer])
    assert kept == [known, needs_known]

    produced = record("<m:SyncState>SY00001</m:SyncState>", "<m:SyncState>SY00002</m:SyncState>")
    stale = record("<m:SyncState>SY00777</m:SyncState>", "<x/>")
    fresh = record("<m:SyncState>SY00002</m:SyncState>", "<x/>")
    assert rebase_ews([produced, stale, fresh]) == 2  # SY00001 was never produced, SY00777 neither
    assert "SY00777" not in stale["request"]["text"]
    assert "SY00002" in fresh["request"]["text"]


def test_every_sequence_has_its_committed_file_and_nothing_else_is_there() -> None:
    committed = {path.stem for path in discover(REAL_DIR)}
    assert committed == {sequence.name for sequence in SEQUENCES}
