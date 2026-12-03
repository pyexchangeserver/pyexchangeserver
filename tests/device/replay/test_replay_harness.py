"""The replay harness itself: loader, substitution layer, runner assertions, generator.

``test_replay.py`` replays the corpus; these tests prove the machinery would notice when something
is wrong -- and, above all, that it replays a recording whose ids came from ANOTHER server, which
is what a real device recording is (``test_foreign_*``).
"""

from __future__ import annotations

import base64
import copy
import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)
from sqlalchemy import event
from sqlalchemy.pool import QueuePool

import schema_validation
from inprocess_server import Account, InProcessServer
from pyexchangeserver.eas.query import build_base64_query, parse_query
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.trafficcapture import eas_to_xml
from replay import substitution as sub
from replay.fixtures import FixtureError
from replay.make_seed_corpus import generate
from replay.runner import ReplayOptions, clamp_ping, replay, replay_on
from replay.substitution import Substitutions
from replay.transcript import (
    TranscriptError,
    discover,
    load_transcript,
    parse_transcript,
    xml_to_element,
)

CORPUS = {path.stem: path for path in discover()}
NAMES = sorted(CORPUS)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def read_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


def write_lines(path: Path, lines: list[dict[str, Any]]) -> Path:
    path.write_text(
        "\n".join(json.dumps(line, ensure_ascii=False, separators=(",", ":")) for line in lines)
        + "\n",
        "utf-8",
    )
    return path


def requests_of(lines: list[dict[str, Any]], command: str) -> list[dict[str, Any]]:
    return [
        line
        for line in lines
        if (line.get("eas") or {}).get("cmd") == command
        or command in (line.get("ews") or {}).get("ops", [])
    ]


def set_eas_body(body: dict[str, Any], tree: Element) -> None:
    """Store ``tree`` in a record body the way capture mode does (WBXML and its XML reading)."""
    wire = encode(tree)
    body["wbxml_b64"] = base64.b64encode(wire).decode("ascii")
    body["xml"] = eas_to_xml(tree)[0]
    body["size"] = len(wire)


def foreign(value: str) -> str:
    """A different, equally opaque spelling of an id: what ANOTHER server would have minted."""
    return "Z" + value[::-1]


def foreign_policy_key(value: str) -> str:
    return str(int(value) + 1_000_000_000)


def foreignize_eas_tree(tree: Element) -> None:
    stack = [tree]
    while stack:
        element = stack.pop()
        kind = sub.EAS_IDS.get((element.ns, element.tag))
        text = element.text
        if kind is not None and text and not element.children:
            if kind == sub.POLICY_KEY:
                element.text = foreign_policy_key(text)
            elif text != "0":  # the priming SyncKey and the root ParentId are constants
                element.text = foreign(text)
        stack.extend(element.children)


def foreignize_ews(text: str) -> str:
    root = etree.fromstring(text.encode("utf-8"))
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        local = etree.QName(node).localname
        minted = local != "DistinguishedFolderId" and local.endswith(
            ("FolderId", "ItemId", "AttachmentId")
        )
        if minted and node.get("Id") is not None:
            node.set("Id", foreign(node.get("Id") or ""))
        for attr in ("ChangeKey", "RootItemChangeKey"):
            if node.get(attr):
                node.set(attr, foreign(node.get(attr) or ""))
        if local in ("SyncState", "SubscriptionId", "Watermark") and node.text and not len(node):
            node.text = foreign(node.text)
    return etree.tostring(root, xml_declaration=True, encoding="utf-8").decode("utf-8")


def foreignize(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same session as if a different server had run it: every minted id spelled differently,
    consistently across requests, responses, query strings and policy-key headers."""
    out = copy.deepcopy(lines)
    for line in out:
        if line.get("proto") == "EAS" and line.get("method") != "OPTIONS":
            for side in ("request", "response"):
                body = line[side]
                if body.get("wbxml_b64"):
                    tree = decode(base64.b64decode(body["wbxml_b64"]))
                    foreignize_eas_tree(tree)
                    set_eas_body(body, tree)
            query = parse_query(line["query"])
            if query.policy_key:
                query.policy_key = int(foreign_policy_key(str(query.policy_key)))
                from urllib.parse import quote

                line["query"] = quote(build_base64_query(query), safe="")
            headers = line["request_headers"]
            if "X-MS-PolicyKey" in headers:
                headers["X-MS-PolicyKey"] = foreign_policy_key(headers["X-MS-PolicyKey"])
        elif line.get("proto") == "EWS":
            for side in ("request", "response"):
                if "text" in line[side]:
                    line[side]["text"] = foreignize_ews(line[side]["text"])
    return out


# --------------------------------------------------------------------------- #
# The replay of the committed corpus is exercised in test_replay.py; here: foreign ids
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", NAMES)
async def test_foreign_ids_are_substituted(name: str, tmp_path: Path) -> None:
    """A recording whose every id was minted by another server replays clean."""
    original = read_lines(CORPUS[name])
    changed = foreignize(original)
    assert changed != original, "foreignize() should have changed the transcript"
    path = write_lines(tmp_path / f"{name}.jsonl", changed)
    report = await replay(load_transcript(path), tmp_path / "server")
    assert report.ok, "\n" + report.format_failure()


@pytest.mark.parametrize("name", NAMES)
async def test_foreign_ids_fail_without_the_substitution_layer(name: str, tmp_path: Path) -> None:
    """The negative control: the same foreign recording is rejected when ids are sent verbatim."""
    path = write_lines(tmp_path / f"{name}.jsonl", foreignize(read_lines(CORPUS[name])))
    report = await replay(
        load_transcript(path), tmp_path / "server", ReplayOptions(substitute=False)
    )
    assert not report.ok
    failed = next(result for result in report.results if not result.ok)
    assert failed.step.number > 1, "the bring-up's first request carries no ids to get wrong"


@pytest.mark.parametrize("name", NAMES)
async def test_requests_given_only_as_xml_replay_the_same(name: str, tmp_path: Path) -> None:
    """Without ``wbxml_b64`` on any EAS request the readable ``xml`` form is encoded instead."""
    lines = read_lines(CORPUS[name])
    for line in lines:
        if line.get("proto") == "EAS" and line.get("method") == "POST":
            line["request"].pop("wbxml_b64", None)
    path = write_lines(tmp_path / f"{name}.jsonl", lines)
    report = await replay(load_transcript(path), tmp_path / "server")
    assert report.ok, "\n" + report.format_failure()


# --------------------------------------------------------------------------- #
# The runner notices things
# --------------------------------------------------------------------------- #


async def _replay_edit(
    name: str, tmp_path: Path, edit: Any, options: ReplayOptions | None = None
) -> Any:
    lines = read_lines(CORPUS[name])
    edit(lines)
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = write_lines(tmp_path / f"{name}.jsonl", lines)
    return await replay(load_transcript(path), tmp_path / "server", options or ReplayOptions())


async def test_http_status_mismatch_is_reported(tmp_path: Path) -> None:
    def edit(lines: list[dict[str, Any]]) -> None:
        requests_of(lines, "FolderSync")[0]["status"] = 500

    report = await _replay_edit("ios_eas_bringup", tmp_path, edit)
    assert not report.ok
    (failure,) = [r for r in report.results if not r.ok]
    assert "HTTP status 200, expected 500" in failure.problems[0]
    assert "FolderSync" in failure.step.label


async def test_eas_status_mismatch_is_reported(tmp_path: Path) -> None:
    def edit(lines: list[dict[str, Any]]) -> None:
        body = requests_of(lines, "FolderSync")[0]["response"]
        tree = decode(base64.b64decode(body["wbxml_b64"]))
        status = tree.find("Status")
        assert status is not None
        status.text = "9"
        set_eas_body(body, tree)

    report = await _replay_edit("ios_eas_bringup", tmp_path, edit)
    (failure,) = [r for r in report.results if not r.ok]
    assert "EAS Status" in failure.problems[0] and "'9'" in failure.problems[0]


async def test_ews_response_class_mismatch_is_reported(tmp_path: Path) -> None:
    def edit(lines: list[dict[str, Any]]) -> None:
        body = requests_of(lines, "GetFolder")[0]["response"]
        body["text"] = body["text"].replace('ResponseClass="Success"', 'ResponseClass="Warning"', 1)

    report = await _replay_edit("macos_ews_bringup", tmp_path, edit)
    (failure,) = [r for r in report.results if not r.ok]
    assert "EWS responses" in failure.problems[0] and "Warning" in failure.problems[0]


async def test_a_body_that_became_empty_is_reported(tmp_path: Path) -> None:
    def edit(lines: list[dict[str, Any]]) -> None:
        # The recorded "nothing new" Sync was an empty body; pretend it had content instead.
        sync = requests_of(lines, "Sync")[2]
        sync["response"] = copy.deepcopy(requests_of(lines, "Sync")[0]["response"])

    report = await _replay_edit("ios_eas_bringup", tmp_path, edit)
    (failure,) = [r for r in report.results if not r.ok]
    assert "empty" in failure.problems[0]


@pytest.mark.no_schema_validation
async def test_schema_violations_are_reported_with_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    violation = schema_validation.Violation("EAS", "FolderSync", "FolderSync/Status", "bad")
    monkeypatch.setattr(
        schema_validation,
        "validate_eas",
        lambda wbxml, command: [violation] if command == "FolderSync" else [],
    )
    report = await _replay_edit("ios_eas_bringup", tmp_path, lambda lines: None)
    (failure,) = [r for r in report.results if not r.ok]
    assert failure.problems == [f"schema violation: {violation}"]


@pytest.mark.parametrize(
    ("expectation", "fails"),
    [
        ({"path": "//AirSync:Collection/AirSync:Status", "equals": "1"}, False),
        ({"path": "//AirSync:Collection/AirSync:Status", "equals": "2"}, True),
        ({"path": "//Email:Subject[.='Welcome to your new mailbox']", "exists": True}, False),
        ({"path": "//Email:Subject[.='No such mail']", "exists": True}, True),
        ({"path": "//Email:Subject[.='No such mail']", "exists": False}, False),
        ({"path": "//AirSync:Collection", "count": 5}, False),
        ({"path": "//AirSync:Collection", "count": 4}, True),
        ({"path": "count(//AirSync:Collection)", "equals": 5}, False),
        ({"path": "//Email:Subject", "contains": "Welcome"}, False),
        ({"path": "//Email:Subject", "contains": "Nothing"}, True),
        ({"path": "//Email:Subject", "matches": "^Welcome .* mailbox$"}, False),
        ({"path": "//Email:Subject", "matches": "^Quarterly"}, True),
        ({"path": "//AirSync:Nope[", "exists": True}, True),
    ],
)
async def test_explicit_expectations(
    expectation: dict[str, Any], fails: bool, tmp_path: Path
) -> None:
    def edit(lines: list[dict[str, Any]]) -> None:
        lines_with_data = requests_of(lines, "Sync")[1]
        lines_with_data["replay"] = {"xpath": [expectation]}

    report = await _replay_edit("ios_eas_bringup", tmp_path, edit)
    assert report.ok is not fails, report.format_failure()
    if fails:
        (failure,) = [r for r in report.results if not r.ok]
        assert "xpath" in failure.problems[0]


async def test_ews_expectations_use_the_soap_prefixes(tmp_path: Path) -> None:
    def edit(lines: list[dict[str, Any]]) -> None:
        requests_of(lines, "GetItem")[0]["replay"] = {
            "xpath": [{"path": "//m:GetItemResponseMessage/m:ResponseCode", "equals": "NoError"}]
        }

    report = await _replay_edit("macos_ews_bringup", tmp_path, edit)
    assert report.ok, report.format_failure()


async def test_replay_http_and_check_status_overrides(tmp_path: Path) -> None:
    def edit(lines: list[dict[str, Any]]) -> None:
        sync = requests_of(lines, "Sync")[1]
        sync["status"] = 500  # the recording says 500 ...
        sync["replay"] = {"http": 200, "check_status": False}  # ... the transcript overrides it

    report = await _replay_edit("ios_eas_bringup", tmp_path, edit)
    assert report.ok, report.format_failure()


async def test_ping_heartbeat_is_compressed(tmp_path: Path) -> None:
    """A 15-minute heartbeat in the recording does not make the replay wait 15 minutes."""

    def edit(lines: list[dict[str, Any]]) -> None:
        body = requests_of(lines, "Ping")[0]["request"]
        tree = decode(base64.b64decode(body["wbxml_b64"]))
        heartbeat = tree.find("HeartbeatInterval")
        assert heartbeat is not None
        heartbeat.text = "900"
        set_eas_body(body, tree)

    started = time.monotonic()
    report = await _replay_edit("ios_eas_bringup", tmp_path, edit)
    assert report.ok, report.format_failure()
    assert time.monotonic() - started < 60


def test_clamp_ping_only_lowers_a_ping_heartbeat() -> None:
    ping = Element("Ping", "Ping")
    ping.add(Element("Ping", "HeartbeatInterval", text="900"))
    heartbeat = ping.find("HeartbeatInterval")
    assert heartbeat is not None
    assert clamp_ping(ping, 1) and heartbeat.text == "1"
    assert not clamp_ping(ping, 5)
    assert not clamp_ping(Element("AirSync", "Sync"), 1)


async def test_streaming_events_are_skipped_not_replayed(tmp_path: Path) -> None:
    record = {
        "v": 1,
        "mailbox": "u@example.com",
        "proto": "EWS",
        "method": "POST",
        "path": "/EWS/Exchange.asmx",
        "query": "",
        "status": 200,
        "ews": {"ops": ["GetStreamingEvents"]},
        "request": {"size": 10, "text": "<x/>"},
        "response": {"size": 10, "text": "<x/>"},
    }
    path = write_lines(tmp_path / "stream.jsonl", [record])
    report = await replay(load_transcript(path), tmp_path / "server")
    assert report.ok and len(report.skipped) == 1
    assert "long-poll" in (report.skipped[0].skipped or "")


async def test_a_failing_step_stops_the_replay_unless_asked_not_to(tmp_path: Path) -> None:
    def edit(lines: list[dict[str, Any]]) -> None:
        requests_of(lines, "Provision")[0]["status"] = 500

    stopped = await _replay_edit("ios_eas_bringup", tmp_path / "a", edit)
    assert len(stopped.results) == 2  # OPTIONS passed, Provision failed, nothing after
    carried_on = await _replay_edit(
        "ios_eas_bringup", tmp_path / "b", edit, ReplayOptions(fail_fast=False)
    )
    assert len(carried_on.results) == 8  # every step ran


async def test_unknown_fixture_kind_is_an_error(tmp_path: Path) -> None:
    lines = read_lines(CORPUS["ios_eas_bringup"])
    lines.insert(1, {"fixture": {"kind": "teleport"}})
    path = write_lines(tmp_path / "bad.jsonl", lines)
    with pytest.raises(FixtureError, match="teleport"):
        await replay(load_transcript(path), tmp_path / "server")


# --------------------------------------------------------------------------- #
# The corpus is what capture mode writes
# --------------------------------------------------------------------------- #

CAPTURE_KEYS = {
    "v",
    "ts",
    "mailbox",
    "proto",
    "method",
    "path",
    "query",
    "status",
    "duration_ms",
    "user_agent",
    "request_headers",
    "response_headers",
    "streamed",
    "request",
    "response",
}


@pytest.mark.parametrize("name", NAMES)
def test_corpus_lines_have_the_capture_record_shape(name: str) -> None:
    lines = read_lines(CORPUS[name])
    assert "transcript" in lines[0], "metadata line first"
    for line in lines[1:]:
        if "fixture" in line:
            continue
        missing = CAPTURE_KEYS - set(line) - ({"duration_ms"} if "replay" in line else set())
        assert not missing, f"{name}: record lacks {sorted(missing)}"
        assert line["v"] == 1 and line["proto"] in ("EAS", "EWS")
        assert "Authorization" not in json.dumps(line["request_headers"])


def test_the_meeting_response_has_exactly_the_captured_shape() -> None:
    """The 2026-07-31 iPhone capture: UserResponse, CollectionId, RequestId only; 16.1; this UA."""
    transcript = load_transcript(CORPUS["ios_eas_meeting_response"])
    (step,) = [s for s in transcript.steps if s.command == "MeetingResponse"]
    request = step.request_tree
    assert request is not None
    (entry,) = request.children
    assert [c.tag for c in entry.children] == ["UserResponse", "CollectionId", "RequestId"]
    user_response = entry.find("UserResponse")
    assert user_response is not None and user_response.text == "1"
    assert step.request_headers["MS-ASProtocolVersion"] == "16.1"
    assert step.request_headers["User-Agent"] == "Apple-iPhone17C2/2306.84"
    assert parse_query(step.query).protocol_version == "16.1"


def test_ews_transcript_uses_apples_request_server_version() -> None:
    transcript = load_transcript(CORPUS["macos_ews_bringup"])
    for step in transcript.steps:
        assert step.request_body is not None
        assert b'<t:RequestServerVersion Version="Exchange2007_SP1"/>' in step.request_body
        assert step.request_headers["User-Agent"].startswith("AppleExchangeWebServices/836.40.1")
    assert [s.command for s in transcript.steps][:4] == [
        "GetFolder",
        "SyncFolderHierarchy",
        "SyncFolderHierarchy",
        "SyncFolderItems",
    ]


async def test_the_generator_still_produces_replayable_transcripts(tmp_path: Path) -> None:
    """Guards the generator against rot: what it writes today replays clean today."""
    written = await generate(tmp_path / "out")
    assert sorted(p.stem for p in written) == NAMES
    for path in written:
        report = await replay(load_transcript(path), tmp_path / f"server-{path.stem}")
        assert report.ok, "\n" + report.format_failure()


async def test_the_server_releases_every_sqlite_connection_when_it_closes(
    tmp_path: Path,
) -> None:
    """Windows cannot delete a temp dir holding an open ``server.db``; so close must dispose."""
    transcript = load_transcript(CORPUS["ios_eas_bringup"])
    accounts = [Account(address) for address in transcript.mailboxes]
    server = InProcessServer(tmp_path / "server", accounts)
    closed: list[object] = []
    event.listen(server.engine, "close", lambda conn, _record: closed.append(conn))
    async with server:
        report = await replay_on(transcript, server, ReplayOptions())
        pool = server.engine.pool
        assert isinstance(pool, QueuePool)  # file-backed SQLite pools its connections
        pooled = pool.checkedin()  # idle connections still open on server.db
    assert report.ok, "\n" + report.format_failure()
    assert pooled > 0  # the premise: the pool does hold open handles at this point
    assert len(closed) == pooled  # ... and leaving the server closed every one of them


# --------------------------------------------------------------------------- #
# Loader
# --------------------------------------------------------------------------- #


def _record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "v": 1,
        "mailbox": "U@Example.com",
        "proto": "EWS",
        "method": "POST",
        "path": "/EWS/Exchange.asmx",
        "query": "",
        "status": 200,
        "request": {"size": 1, "text": "<x/>"},
        "response": {"size": 1, "text": "<x/>"},
    }
    record.update(overrides)
    return record


def _text(*lines: Any) -> str:
    return "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines)


def test_loader_handles_comments_metadata_fixtures_and_extra_mailboxes() -> None:
    transcript = parse_transcript(
        _text(
            "# a comment",
            "",
            {"transcript": {"name": "n", "synthetic": True, "mailboxes": ["Other@example.com"]}},
            {"fixture": {"kind": "mail", "subject": "s", "mailbox": "third@example.com"}},
            _record(),
            _record(method="OPTIONS", proto="EAS", path="/Microsoft-Server-ActiveSync"),
        ),
        Path("t.jsonl"),
    )
    assert transcript.name == "n"
    assert transcript.mailboxes == ("u@example.com", "other@example.com", "third@example.com")
    assert [type(e).__name__ for e in transcript.entries] == ["Fixture", "Step", "Step"]
    options = transcript.steps[1]
    assert options.method == "OPTIONS" and options.request_body == b""
    assert transcript.steps[0].label.startswith("step 1 (line 5: EWS ?")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("{not json", "not valid JSON"),
        ("[1]", "must be a JSON object"),
        (_text(_record(), {"transcript": {}}), "must come first"),
        (_text(_record(mailbox="")), "no mailbox"),
        (_text(_record(proto="IMAP")), "proto must be"),
        (_text(_record(path="nope")), "usable path"),
        (_text(_record(status="200")), "integer status"),
        (_text({"fixture": {"subject": "x"}}, _record()), "'kind'"),
        (_text({"transcript": {}}), "no request/response lines"),
        (_text(_record(replay=[1])), "'replay' must be an object"),
    ],
)
def test_loader_rejects_bad_files(text: str, message: str) -> None:
    with pytest.raises(TranscriptError, match=message):
        parse_transcript(text, Path("t.jsonl"))


def test_loader_marks_unavailable_bodies() -> None:
    cut = parse_transcript(
        _text(_record(request={"size": 9_999_999, "truncated": True, "text": "<x"})),
        Path("t.jsonl"),
    )
    assert cut.steps[0].request_body is None  # the runner reports "cut or withheld"
    withheld = parse_transcript(
        _text(
            _record(
                proto="EAS",
                path="/Microsoft-Server-ActiveSync",
                request={"size": 40, "wbxml_withheld": "credential"},
            )
        ),
        Path("t.jsonl"),
    )
    assert withheld.steps[0].request_body is None


def test_xml_round_trips_through_the_capture_reading() -> None:
    tree = Element("AirSync", "Sync")
    collection = tree.add(Element("AirSync", "Collections")).add(Element("AirSync", "Collection"))
    collection.add(Element("AirSync", "SyncKey", text="a<&>b"))
    collection.add(Element("Email2", "ConversationId", data=b"\x00\x01\xfe"))
    collection.add(Element("AirSyncBase", "Data", text="  padded \r\n"))
    collection.add(Element("AirSync", "GetChanges"))
    assert encode(xml_to_element(eas_to_xml(tree)[0])) == encode(tree)


def test_xml_without_a_namespace_is_rejected() -> None:
    with pytest.raises(TranscriptError, match="no namespace"):
        xml_to_element("<Sync/>")


# --------------------------------------------------------------------------- #
# Substitution layer
# --------------------------------------------------------------------------- #


def _collection(cid: str, key: str, *adds: tuple[str, str]) -> Element:
    node = Element("AirSync", "Collection")
    node.add(Element("AirSync", "SyncKey", text=key))
    node.add(Element("AirSync", "CollectionId", text=cid))
    node.add(Element("AirSync", "Status", text="1"))
    if adds:
        commands = node.add(Element("AirSync", "Commands"))
        for server_id, subject in adds:
            add = commands.add(Element("AirSync", "Add"))
            add.add(Element("AirSync", "ServerId", text=server_id))
            add.add(Element("AirSync", "ApplicationData")).add(
                Element("Email", "Subject", text=subject)
            )
    return node


def _sync(*collections: Element) -> Element:
    root = Element("AirSync", "Sync")
    holder = root.add(Element("AirSync", "Collections"))
    for collection in collections:
        holder.add(collection)
    return root


def _sync_request(cid: str, key: str, *, server_id: str | None = None) -> Element:
    collection = Element("AirSync", "Collection")
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=cid))
    if server_id:
        change = collection.add(Element("AirSync", "Commands")).add(Element("AirSync", "Delete"))
        change.add(Element("AirSync", "ServerId", text=server_id))
    return _sync(collection)


def test_sync_keys_are_scoped_per_collection_and_device() -> None:
    subs = Substitutions()
    recorded = _sync(_collection("5", "7"), _collection("8", "7"))  # the SAME key text twice
    live = _sync(_collection("2", "live-a"), _collection("3", "live-b"))
    subs.learn_eas(recorded, live, "dev")
    notes: list[str] = []
    one, two = _sync_request("5", "7"), _sync_request("8", "7")
    subs.rewrite_eas_tree(one, "dev", notes)
    subs.rewrite_eas_tree(two, "dev", notes)
    assert one.children[0].children[0].children[0].text == "live-a"
    assert two.children[0].children[0].children[0].text == "live-b"
    assert one.children[0].children[0].children[1].text == "2"  # the CollectionId followed too
    other_device = _sync_request("5", "7")
    subs.rewrite_eas_tree(other_device, "other", notes)
    assert other_device.children[0].children[0].children[0].text == "7"  # no mapping, left alone
    assert any("no live counterpart" in note for note in notes)


def test_priming_key_zero_is_never_substituted() -> None:
    subs = Substitutions()
    subs.learn(sub.SYNC_KEY, "dev/5", "0", "oops")
    request = _sync_request("5", "0")
    assert not subs.rewrite_eas_tree(request, "dev", [])


def test_collections_pair_by_folder_even_when_the_response_reorders_them() -> None:
    subs = Substitutions()
    subs.learn(sub.FOLDER_ID, "", "5", "2")
    subs.learn(sub.FOLDER_ID, "", "8", "3")
    recorded = _sync(_collection("5", "k5"), _collection("8", "k8"))
    live = _sync(_collection("3", "live8"), _collection("2", "live5"))  # swapped
    subs.learn_eas(recorded, live, "dev")
    assert subs.lookup(sub.SYNC_KEY, "dev/5", "k5") == "live5"
    assert subs.lookup(sub.SYNC_KEY, "dev/8", "k8") == "live8"


def test_items_pair_by_identity_not_position() -> None:
    subs = Substitutions()
    recorded = _sync(_collection("5", "k", ("5:1", "alpha"), ("5:2", "beta")))
    live = _sync(_collection("2", "l", ("2:20", "beta"), ("2:10", "alpha")))
    subs.learn_eas(recorded, live, "dev")
    assert subs.lookup(sub.ITEM_ID, "", "5:1") == "2:10"
    assert subs.lookup(sub.ITEM_ID, "", "5:2") == "2:20"
    request = _sync_request("5", "k", server_id="5:2")
    subs.rewrite_eas_tree(request, "dev", [])
    delete = request.children[0].children[0].children[2].children[0]
    assert delete.children[0].text == "2:20"


def test_items_without_identity_pair_by_position_only_when_counts_match() -> None:
    def deletes(*ids: str) -> Element:
        collection = _collection("5", "k")
        commands = collection.add(Element("AirSync", "Commands"))
        for server_id in ids:
            commands.add(Element("AirSync", "Delete")).add(
                Element("AirSync", "ServerId", text=server_id)
            )
        return _sync(collection)

    subs = Substitutions()
    subs.learn_eas(deletes("5:1", "5:2"), deletes("2:11", "2:12"), "dev")
    assert subs.lookup(sub.ITEM_ID, "", "5:2") == "2:12"
    subs = Substitutions()
    subs.learn_eas(deletes("5:1", "5:2"), deletes("2:11"), "dev")  # counts differ: guess nothing
    assert subs.count(sub.ITEM_ID) == 0


def test_query_and_policy_key_header_are_rewritten_base64_and_plain() -> None:
    from urllib.parse import quote

    from pyexchangeserver.eas.query import EasQuery

    subs = Substitutions()
    subs.learn(sub.POLICY_KEY, "dev", "111", "222")
    subs.learn(sub.FOLDER_ID, "", "5", "2")
    base = EasQuery(
        command="Sync",
        device_id="dev",
        device_type="iPhone",
        protocol_version="16.1",
        policy_key=111,
        params={"CollectionId": "5"},
    )
    notes: list[str] = []
    query, device = subs.rewrite_eas_query(quote(build_base64_query(base), safe=""), "", notes)
    parsed = parse_query(query)
    assert device == "dev" and parsed.policy_key == 222 and parsed.params["CollectionId"] == "2"
    assert parsed.command == "Sync" and parsed.protocol_version == "16.1"
    nothing_known = replace(base, policy_key=7, params={"CollectionId": "9"})
    untouched = quote(build_base64_query(nothing_known), safe="")
    assert subs.rewrite_eas_query(untouched, "dev", notes)[0] == untouched  # byte for byte
    plain, _ = subs.rewrite_eas_query(
        "Cmd=Sync&User=a&DeviceId=dev&DeviceType=x&CollectionId=5", "", notes
    )
    assert "CollectionId=2" in plain and "Cmd=Sync" in plain
    assert subs.rewrite_policy_header("111", "dev") == "222"
    assert subs.rewrite_policy_header("999", "dev") == "999"


SOAP = (
    '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" '
    'xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages" '
    'xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types">'
    "<soap:Body>{}</soap:Body></soap:Envelope>"
)


def test_ews_ids_change_keys_and_sync_states_are_mapped_by_scope() -> None:
    subs = Substitutions()
    request = SOAP.format(
        '<m:SyncFolderItems><m:SyncFolderId><t:FolderId Id="F-REC"/></m:SyncFolderId>'
        "</m:SyncFolderItems>"
    )
    recorded = SOAP.format(
        "<m:SyncFolderItemsResponse><m:SyncState>S-REC</m:SyncState>"
        '<t:ItemId Id="I-REC" ChangeKey="CK1"/><t:ItemId Id="J-REC" ChangeKey="CK1"/>'
        "</m:SyncFolderItemsResponse>"
    )
    live = SOAP.format(
        "<m:SyncFolderItemsResponse><m:SyncState>S-LIVE</m:SyncState>"
        '<t:ItemId Id="I-LIVE" ChangeKey="LK-I"/><t:ItemId Id="J-LIVE" ChangeKey="LK-J"/>'
        "</m:SyncFolderItemsResponse>"
    )
    subs.learn_ews(recorded, live, request)
    notes: list[str] = []
    out, changed = subs.rewrite_ews(
        SOAP.format(
            '<m:SyncFolderItems><m:SyncFolderId><t:FolderId Id="F-REC"/></m:SyncFolderId>'
            "<m:SyncState>S-REC</m:SyncState></m:SyncFolderItems>"
            '<t:DistinguishedFolderId Id="inbox" ChangeKey="x"/>'
            '<t:ItemId Id="J-REC" ChangeKey="CK1"/><t:ItemId Id="Q" ChangeKey="CK1"/>'
        ),
        notes,
    )
    assert changed
    assert "<m:SyncState>S-LIVE</m:SyncState>" in out
    assert 'Id="J-LIVE" ChangeKey="LK-J"' in out  # the same recorded ChangeKey, scoped per item
    assert 'DistinguishedFolderId Id="inbox"' in out
    assert 'Id="Q"' in out and any("'Q'" in note for note in notes)
    # a different folder's SyncState does not pick up this one's mapping
    other, _ = subs.rewrite_ews(
        SOAP.format(
            '<m:SyncFolderItems><m:SyncFolderId><t:FolderId Id="G-REC"/></m:SyncFolderId>'
            "<m:SyncState>S-REC</m:SyncState></m:SyncFolderItems>"
        ),
        notes,
    )
    assert "<m:SyncState>S-REC</m:SyncState>" in other


def test_untouched_ews_request_is_returned_verbatim() -> None:
    subs = Substitutions()
    text = SOAP.format('<m:GetFolder><t:DistinguishedFolderId Id="inbox"/></m:GetFolder>')
    assert subs.rewrite_ews(text, []) == (text, False)


def test_a_replay_stands_at_the_moment_of_its_recording_not_at_today() -> None:
    """A Sync with a one-month FilterType shows the mail of the month before now: the recorded
    mailbox is dated, so the server's sync clock is a day after its newest fixture, whatever day the
    replay runs on."""
    from datetime import UTC, datetime

    from replay.runner import recorded_moment

    transcript = load_transcript(
        Path(__file__).parents[1] / "real" / "corpus_real" / "real_iphone_eas_session.jsonl"
    )
    assert recorded_moment(transcript) == datetime(2026, 10, 16, 22, 39, 27, tzinfo=UTC)
