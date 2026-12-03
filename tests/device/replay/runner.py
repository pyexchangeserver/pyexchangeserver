"""Replay a transcript against a fresh in-process server and check every step.

Per request/response pair:

1. **Substitute** -- recorded ids in the request (query, headers, body) are replaced by the live
   ones learned from earlier steps (:mod:`replay.substitution`).
2. **Send** it as the recorded device would (recorded path, query, headers, body; Basic auth added).
3. **Assert**
   * the HTTP status equals the recorded one (or the ``replay.http`` expectation);
   * the response is schema-valid -- Microsoft's XSDs, through the same validators the whole suite
     uses (``tests/support/schema_validation.py``; ``known_violations.py`` entries are honoured);
   * every EAS ``Status`` / every EWS ``ResponseClass`` + ``ResponseCode`` equals the recorded
     response's (``replay.check_status: false`` turns that off for a step);
   * the transcript's own ``replay.xpath`` expectations hold.
4. **Learn** -- align the recorded and the live response to extend the substitution maps.

Time compression. A real device's Ping waits up to 15 minutes; the replay has no changes to wake it
and no patience, so a Ping's ``HeartbeatInterval`` is clamped to
:attr:`ReplayOptions.ping_heartbeat` seconds and its Status 1 ("nothing changed") and 2
("changes") are treated as the same answer -- which one a Ping gives depends on timing, not on
correctness. EWS ``GetStreamingEvents`` steps are not replayed at all (the shortest connection is a
minute): they are reported as skipped.

A failing step stops the replay by default (``fail_fast``): everything after it ran with ids that
were never learned, so only the first failure is meaningful.
"""

from __future__ import annotations

import asyncio
import base64
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from unittest import mock

from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)
from yarl import URL

import schema_validation
from inprocess_server import Account, InProcessServer
from pyexchangeserver.eas.codepages import CODE_PAGE_NAMESPACES
from pyexchangeserver.eas.commands import sync as eas_sync
from pyexchangeserver.eas.query import EasQueryError, parse_query
from pyexchangeserver.eas.wbxml import Element, WbxmlError, decode, encode
from pyexchangeserver.trafficcapture import eas_to_xml
from replay.fixtures import apply_fixture
from replay.substitution import Substitutions, SubstitutionSet, clone_tree
from replay.transcript import Fixture, Step, Transcript

_XML = etree.XMLParser(resolve_entities=False, no_network=True)
EWS_NAMESPACES = {
    "m": "http://schemas.microsoft.com/exchange/services/2006/messages",
    "t": "http://schemas.microsoft.com/exchange/services/2006/types",
    "soap": "http://schemas.xmlsoap.org/soap/envelope/",
}
EAS_NAMESPACES = {name: name for name in CODE_PAGE_NAMESPACES.values()}


@dataclass(frozen=True)
class ReplayOptions:
    #: Seconds a Ping may wait (a recorded HeartbeatInterval above this is lowered to it).
    ping_heartbeat: int = 1
    #: Turn the substitution layer off (tests use this to prove it is load-bearing).
    substitute: bool = True
    #: Stop at the first step with a problem.
    fail_fast: bool = True
    #: Hard limit on one request, seconds.
    step_timeout: float = 90.0


@dataclass
class StepResult:
    step: Step
    live_status: int | None = None
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    skipped: str | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass
class ReplayReport:
    transcript: Transcript
    results: list[StepResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(result.ok for result in self.results)

    @property
    def skipped(self) -> list[StepResult]:
        return [result for result in self.results if result.skipped]

    def format_failure(self) -> str:
        done = sum(1 for result in self.results if result.ok)
        lines = [
            f"replay of {self.transcript.path.name}: {done} of "
            f"{len(self.transcript.steps)} steps passed"
        ]
        for result in self.results:
            if result.ok:
                continue
            lines.append(f"  FAILED {result.step.label}")
            lines.extend(f"    - {problem}" for problem in result.problems)
            lines.extend(f"    . {note}" for note in result.notes)
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Public entry points
# --------------------------------------------------------------------------- #


async def replay(
    transcript: Transcript, directory: Path, options: ReplayOptions | None = None
) -> ReplayReport:
    """Replay ``transcript`` on a fresh server (state under ``directory``)."""
    names = {
        str(k).lower(): str(v) for k, v in (transcript.meta.get("display_names") or {}).items()
    }
    accounts = [
        Account(address, display_name=names.get(address, "")) for address in transcript.mailboxes
    ]
    async with InProcessServer(directory, accounts) as server:
        return await replay_on(transcript, server, options or ReplayOptions())


def recorded_moment(transcript: Transcript) -> datetime | None:
    """The moment the mailbox of ``transcript`` was seen at: a day after its newest dated fixture
    (``None`` for a transcript with no dated fixture)."""
    dates: list[datetime] = []
    for entry in transcript.entries:
        if isinstance(entry, Fixture) and isinstance(entry.spec.get("date"), str):
            try:
                dates.append(parsedate_to_datetime(entry.spec["date"]).astimezone(UTC))
            except (TypeError, ValueError):
                continue
    return max(dates) + timedelta(days=1) if dates else None


@contextmanager
def clock_of_the_recording(transcript: Transcript) -> Iterator[None]:
    """The server's sync clock stands at the moment of the recording: the fixtures are dated then,
    and a Sync with a FilterType (one month, for the iPhone) shows the mail of the window ending
    now, so on the day the window had passed them the replay would be a different mailbox."""
    moment = recorded_moment(transcript)
    if moment is None:
        yield
        return
    with mock.patch.object(eas_sync, "_now", lambda: moment):
        yield


async def replay_on(
    transcript: Transcript, server: InProcessServer, options: ReplayOptions
) -> ReplayReport:
    with clock_of_the_recording(transcript):
        return await _replay_on(transcript, server, options)


async def _replay_on(
    transcript: Transcript, server: InProcessServer, options: ReplayOptions
) -> ReplayReport:
    report = ReplayReport(transcript)
    substitutions = SubstitutionSet()
    http = server.http()
    default_mailbox = transcript.mailboxes[0]
    for entry in transcript.entries:
        if isinstance(entry, Fixture):
            await apply_fixture(server, entry.spec, default_mailbox)
            continue
        result = await _run_step(entry, server, http, substitutions, options)
        report.results.append(result)
        if not result.ok and options.fail_fast:
            break
    return report


# --------------------------------------------------------------------------- #
# One step
# --------------------------------------------------------------------------- #


def clamp_ping(tree: Element, seconds: int) -> bool:
    """Lower a Ping request's HeartbeatInterval to ``seconds``; True if it changed."""
    if (tree.ns, tree.tag) != ("Ping", "Ping"):
        return False
    heartbeat = tree.find("HeartbeatInterval")
    if heartbeat is None or not heartbeat.text:
        return False
    try:
        current = int(heartbeat.text)
    except ValueError:
        return False
    if current <= seconds:
        return False
    heartbeat.text = str(seconds)
    return True


async def _run_step(
    step: Step,
    server: InProcessServer,
    http: Any,
    substitutions: SubstitutionSet,
    options: ReplayOptions,
) -> StepResult:
    result = StepResult(step)
    if step.proto == "EWS" and "GetStreamingEvents" in (step.record.get("ews") or {}).get(
        "ops", []
    ):
        result.skipped = "GetStreamingEvents is a long-poll (minimum one minute); not replayed"
        return result
    if step.request_body is None:
        result.problems.append("the recording does not hold this request's body (cut or withheld)")
        return result
    subs = substitutions.for_mailbox(step.mailbox)
    notes = result.notes

    query, headers, body = step.query, dict(step.request_headers), step.request_body
    device = step.device_id
    if options.substitute:
        if step.proto == "EAS":
            query, parsed_device = subs.rewrite_eas_query(query, device, notes)
            device = parsed_device or device
            for name in headers:
                if name.lower() == "x-ms-policykey":
                    headers[name] = subs.rewrite_policy_header(headers[name], device)
        if step.request_tree is not None:
            tree = clone_tree(step.request_tree)
            changed = subs.rewrite_eas_tree(tree, device, notes)
            changed |= clamp_ping(tree, options.ping_heartbeat)
            if changed:
                body = encode(tree)
        elif step.proto == "EWS" and body:
            text, changed = subs.rewrite_ews(body.decode("utf-8"), notes)
            if changed:
                body = text.encode("utf-8")
    elif step.request_tree is not None:
        tree = clone_tree(step.request_tree)
        if clamp_ping(tree, options.ping_heartbeat):
            body = encode(tree)

    if step.method != "OPTIONS":
        token = base64.b64encode(
            f"{step.mailbox}:{server.account(step.mailbox).password}".encode()
        ).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    url = URL(f"{step.path}?{query}" if query else step.path, encoded=True)
    try:
        if step.method == "OPTIONS":
            response = await asyncio.wait_for(
                http.options(url, headers=headers), options.step_timeout
            )
        else:
            response = await asyncio.wait_for(
                http.post(url, data=body, headers=headers), options.step_timeout
            )
        live_body = await response.read()
    except TimeoutError:
        result.problems.append(f"no response within {options.step_timeout:g}s")
        return result
    result.live_status = response.status

    _check(step, result, live_body)
    if options.substitute and response.status == 200:
        _learn(step, subs, device, live_body)
    return result


# --------------------------------------------------------------------------- #
# Assertions
# --------------------------------------------------------------------------- #


def eas_statuses(tree: Element | None) -> list[tuple[str, str]]:
    """``(path, value)`` of every ``Status`` element, in document order."""
    found: list[tuple[str, str]] = []

    def walk(element: Element, path: str) -> None:
        here = f"{path}/{element.tag}"
        if element.tag == "Status" and element.text is not None:
            found.append((here, element.text))
        for child in element.children:
            walk(child, here)

    if tree is not None:
        walk(tree, "")
    return found


def _ping_equivalent(
    tree: Element | None, statuses: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """A Ping's Status 1 and 2 are timing, not correctness: compare them as one answer."""
    if tree is None or (tree.ns, tree.tag) != ("Ping", "Ping"):
        return statuses
    return [(path, "1|2" if value in ("1", "2") else value) for path, value in statuses]


def ews_statuses(text: str | None) -> list[tuple[str, str, str]] | None:
    """``(element, ResponseClass, ResponseCode)`` of each response message; None if unparsable."""
    if text is None:
        return None
    try:
        root = etree.fromstring(text.encode("utf-8"), _XML)
    except etree.XMLSyntaxError:
        return None
    found: list[tuple[str, str, str]] = []
    for node in root.iter():
        if isinstance(node.tag, str) and node.get("ResponseClass") is not None:
            code = next(
                (
                    c.text or ""
                    for c in node
                    if isinstance(c.tag, str) and c.tag.endswith("}ResponseCode")
                ),
                "",
            )
            found.append((etree.QName(node).localname, node.get("ResponseClass") or "", code))
    return found


def _live_command(step: Step) -> str:
    try:
        return parse_query(step.query).command
    except EasQueryError:
        return step.command


def _decode_live(body: bytes) -> Element | None:
    try:
        return decode(body) if body else None
    except WbxmlError:
        return None


def _check(step: Step, result: StepResult, live_body: bytes) -> None:
    problems = result.problems
    expected_http = int(step.replay.get("http", step.status))
    if result.live_status != expected_http:
        detail = "" if "http" in step.replay else " (as recorded)"
        problems.append(f"HTTP status {result.live_status}, expected {expected_http}{detail}")
        return
    if expected_http != 200 or step.method == "OPTIONS":
        return

    live_tree: Element | None = None
    live_text: str | None = None
    if step.proto == "EAS":
        live_tree = _decode_live(live_body)
        for violation in schema_validation.validate_eas(live_body, _live_command(step)):
            if schema_validation.match_known(violation) is None:
                problems.append(f"schema violation: {violation}")
    elif step.proto == "EWS":
        live_text = live_body.decode("utf-8", "replace")
        for violation in schema_validation.validate_ews(live_body):
            if schema_validation.match_known(violation) is None:
                problems.append(f"schema violation: {violation}")
    else:
        live_text = live_body.decode("utf-8", "replace")

    if step.replay.get("check_status", True):
        _check_status(step, result, live_tree, live_text, live_body)
    for expectation in step.replay.get("xpath") or []:
        _check_xpath(step, problems, live_tree, live_text, expectation)


def _check_status(
    step: Step,
    result: StepResult,
    live_tree: Element | None,
    live_text: str | None,
    live_body: bytes,
) -> None:
    if step.proto == "EAS":
        recorded_size = (step.record.get("response") or {}).get("size", 0)
        if step.response_tree is None and recorded_size:
            result.notes.append("the recorded response body is unavailable; Status not compared")
            return
        if step.response_tree is None and live_body:
            result.problems.append("the live response has a body, the recorded one was empty")
            return
        if step.response_tree is not None and not live_body:
            result.problems.append("the live response body is empty, the recorded one was not")
            return
        recorded = _ping_equivalent(step.response_tree, eas_statuses(step.response_tree))
        live = _ping_equivalent(live_tree, eas_statuses(live_tree))
        if recorded != live:
            result.problems.append(f"EAS Status {live}, recorded {recorded}")
    elif step.proto == "EWS":
        recorded_ews = ews_statuses(step.response_text)
        if recorded_ews is None:
            result.notes.append("the recorded response is unavailable; ResponseClass not compared")
            return
        live_ews = ews_statuses(live_text)
        if recorded_ews != live_ews:
            result.problems.append(f"EWS responses {live_ews}, recorded {recorded_ews}")


def _scalar(value: Any) -> str:
    """The string value an XPath result compares as."""
    if isinstance(value, list):
        if not value:
            return ""
        value = value[0]
    if isinstance(value, etree._Element):
        return "".join(value.itertext()) if len(value) else (value.text or "")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _check_xpath(
    step: Step,
    problems: list[str],
    live_tree: Element | None,
    live_text: str | None,
    expectation: dict[str, Any],
) -> None:
    path = expectation.get("path")
    if not isinstance(path, str):
        problems.append(f"replay.xpath entry without a path: {expectation!r}")
        return
    try:
        if step.proto == "EAS":
            if live_tree is None:
                problems.append(f"xpath {path}: the live response has no body")
                return
            root = etree.fromstring(eas_to_xml(live_tree)[0].encode("utf-8"), _XML)
            namespaces = EAS_NAMESPACES
        else:
            root = etree.fromstring((live_text or "").encode("utf-8"), _XML)
            namespaces = EWS_NAMESPACES
        value = root.xpath(path, namespaces=namespaces)
    except (etree.XPathError, etree.XMLSyntaxError) as exc:
        problems.append(f"xpath {path}: {exc}")
        return
    count = len(value) if isinstance(value, list) else int(bool(value))
    text = _scalar(value)
    if "equals" in expectation and text != str(expectation["equals"]):
        problems.append(f"xpath {path}: {text!r}, expected {str(expectation['equals'])!r}")
    if "exists" in expectation and (count > 0) != bool(expectation["exists"]):
        problems.append(f"xpath {path}: {'present' if count else 'absent'}, expected the opposite")
    if "count" in expectation:
        number = int(value) if isinstance(value, float) else count
        if number != int(expectation["count"]):
            problems.append(f"xpath {path}: count {number}, expected {expectation['count']}")
    if "contains" in expectation and str(expectation["contains"]) not in text:
        problems.append(f"xpath {path}: {text!r} does not contain {expectation['contains']!r}")
    if "matches" in expectation and re.search(str(expectation["matches"]), text) is None:
        problems.append(f"xpath {path}: {text!r} does not match /{expectation['matches']}/")


# --------------------------------------------------------------------------- #
# Learning
# --------------------------------------------------------------------------- #


def _learn(step: Step, substitutions: Substitutions, device: str, live_body: bytes) -> None:
    if step.proto == "EAS":
        live_tree = _decode_live(live_body)
        if live_tree is not None and step.response_tree is not None:
            substitutions.learn_eas(step.response_tree, live_tree, device)
    elif step.proto == "EWS" and step.response_text is not None:
        request = step.request_body.decode("utf-8", "replace") if step.request_body else ""
        substitutions.learn_ews(step.response_text, live_body.decode("utf-8", "replace"), request)
