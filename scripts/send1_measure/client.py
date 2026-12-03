"""Drive one send path against the scratch server, the way the real client does, and measure the
server process while it works. Not product code.

``python client.py <scenario> <attachment MiB> <run dir> <server pid>``

A measured window: wait until the server is quiet, reset its peak-RSS counter
(``/proc/<pid>/clear_refs`` = 5), run the request(s), wait for the relayed copy at the sink, then
read the peak (``VmHWM``). Everything before the window (sign-in, a rule, a draft's uploads when
not measured) is setup.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import secrets
import sqlite3
import ssl
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import aiohttp
import aiosmtplib
from common import (
    ALICE,
    BOB,
    CAROL,
    DAVE,
    EVE,
    HTTP_PORT,
    LOOPBACK,
    MSA_PORT,
    PASSWORD,
    SMTP_PORT,
    WARM_MIB,
    WEB_PORT,
    Paths,
    build_mime,
    photos,
)

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T

SOURCE_REPLY_ID = "<send1-source-reply@example.invalid>"
SOURCE_FORWARD_ID = "<send1-source-forward@example.invalid>"
SOURCE_FORWARD_WARM_ID = "<send1-source-forward-warm@example.invalid>"
BASE = f"https://{LOOPBACK}:{HTTP_PORT}"
WEB = f"https://{LOOPBACK}:{WEB_PORT}"


def proc_status(pid: int) -> dict[str, int]:
    found: dict[str, int] = {}
    for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition(":")
        if key in ("VmHWM", "VmRSS", "RssAnon", "RssFile", "RssShmem"):
            found[key] = int(value.split()[0]) * 1024
    return found


def proc_cpu(pid: int) -> float:
    fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / 100.0  # utime + stime, clock ticks of 10 ms


def file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def sink_lines(paths: Paths) -> list[dict]:
    if not paths.sink_log.exists():
        return []
    return [
        json.loads(line)
        for line in paths.sink_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class Recorder:
    def __init__(self, scenario: str, attach_mib: float, paths: Paths, pid: int) -> None:
        self.scenario = scenario
        self.attach_mib = attach_mib
        self.paths = paths
        self.pid = pid
        self.windows: list[dict] = []
        self.current: dict | None = None
        self.extra: dict = {}

    async def quiet(self) -> None:
        previous = proc_status(self.pid)["VmRSS"]
        for _ in range(40):
            await asyncio.sleep(0.5)
            now = proc_status(self.pid)["VmRSS"]
            if abs(now - previous) < (1 << 20):
                return
            previous = now

    @asynccontextmanager
    async def window(self, name: str, *, relays: int):
        await self.quiet()
        received_before = len(sink_lines(self.paths))
        Path(f"/proc/{self.pid}/clear_refs").write_text("5", encoding="utf-8")
        start = proc_status(self.pid)
        window: dict[str, Any] = {
            "name": name,
            "t0": time.monotonic(),
            "rss0": start["VmRSS"],
            "anon0": start.get("RssAnon", 0),
            "cpu0": proc_cpu(self.pid),
            "wal0": file_size(self.paths.db.with_name(self.paths.db.name + "-wal")),
            "db0": file_size(self.paths.db),
            "requests": [],
        }
        self.current = window
        try:
            yield window
            window["t_reply"] = time.monotonic()
            deadline = time.monotonic() + 600
            while len(sink_lines(self.paths)) < received_before + window.get("relays", relays):
                if time.monotonic() > deadline:
                    window["relay_timeout"] = True
                    break
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.5)  # the relay settles its row after the sink's reply
        finally:
            end = proc_status(self.pid)
            window.update(
                t1=time.monotonic(),
                hwm=end["VmHWM"],
                rss1=end["VmRSS"],
                anon1=end.get("RssAnon", 0),
                cpu1=proc_cpu(self.pid),
                wal1=file_size(self.paths.db.with_name(self.paths.db.name + "-wal")),
                db1=file_size(self.paths.db),
                relayed=sink_lines(self.paths)[received_before:],
            )
            self.windows.append(window)
            self.current = None

    @asynccontextmanager
    async def request(self, name: str, size: int):
        entry = {"name": name, "bytes": size, "t0": time.monotonic()}
        try:
            yield entry
        finally:
            entry["t1"] = time.monotonic()
            if self.current is not None:
                self.current["requests"].append(entry)

    def save(self, extra: dict) -> None:
        self.paths.result.write_text(
            json.dumps(
                {
                    "scenario": self.scenario,
                    "attach_mib": self.attach_mib,
                    "windows": self.windows,
                    **self.extra,
                    **extra,
                },
                indent=1,
            ),
            encoding="utf-8",
        )


def scratch_query(paths: Paths, sql: str, *args: object) -> list[tuple]:
    connection = sqlite3.connect(f"file:{paths.db}?mode=ro", uri=True)
    try:
        return connection.execute(sql, args).fetchall()
    finally:
        connection.close()


def mailbox_ids(paths: Paths) -> dict[str, int]:
    rows = scratch_query(
        paths,
        "SELECT u.primary_address, m.id FROM mailbox m JOIN user u ON u.id = m.owner_user_id",
    )
    return dict(rows)


def message_mime(attach_mib: float, subject: str, **kwargs: Any) -> bytes:
    return build_mime(
        attach_mib,
        sender=f"Alice <{ALICE}>",
        to=[f"Carol <{CAROL}>"],
        cc=[f"Bob <{BOB}>"],
        subject=subject,
        **kwargs,
    )


def _mailbox_xml(address: str, name: str | None = None) -> str:
    named = f"<t:Name>{escape(name)}</t:Name>" if name else ""
    return f"<t:Mailbox>{named}<t:EmailAddress>{address}</t:EmailAddress></t:Mailbox>"


def _check_ews(response, what: str) -> None:  # noqa: ANN001
    classes = [el.get("ResponseClass") for el in response.iter() if el.get("ResponseClass")]
    if not classes or any(c != "Success" for c in classes):
        codes = [el.text for el in response.iter(f"{{{NS_M}}}ResponseCode")]
        raise RuntimeError(f"{what}: {classes} {codes}")


# --------------------------------------------------------------------------- the scenarios
def plan(rec: Recorder) -> list[tuple[str, float]]:
    """A warm-up send (one small photo), then the measured one."""
    return [("warmup", WARM_MIB), ("send", rec.attach_mib)]


async def eas_sendmail(rec: Recorder, http: aiohttp.ClientSession) -> None:
    eas = EasClient(
        http,
        username=ALICE,
        password=PASSWORD[ALICE],
        device_id="ApplSEND1A",
        device_type="iPhone",
        base_url=BASE,
    )
    for name, size in plan(rec):
        mime = message_mime(size, "Holiday photos")
        async with rec.window(name, relays=1), rec.request("SendMail", len(mime)):
            await eas.send_mail(mime, client_id=secrets.token_hex(8), save_to_sent=True)
        del mime


async def _eas_smart(rec: Recorder, http: aiohttp.ClientSession, command: str) -> None:
    eas = EasClient(
        http,
        username=ALICE,
        password=PASSWORD[ALICE],
        device_id="ApplSEND1A",
        device_type="iPhone",
        base_url=BASE,
    )
    for name, size in plan(rec):
        if command == "SmartReply":
            source_id = SOURCE_REPLY_ID
        else:
            source_id = SOURCE_FORWARD_WARM_ID if name == "warmup" else SOURCE_FORWARD_ID
        ((mid, fid),) = scratch_query(
            rec.paths,
            "SELECT i.mid, f.fid FROM item i JOIN folder f ON f.id = i.folder_id "
            "WHERE i.internet_message_id = ? AND f.special_role = 'inbox'",
            source_id,
        )
        if command == "SmartReply":
            mime = message_mime(
                size,
                "Re: Lunch on Friday?",
                extra={"In-Reply-To": source_id, "References": source_id},
            )
        else:  # the phone sends its text; the server attaches the original's photos
            mime = message_mime(0, "Fwd: The photos", text="Look at these.\n")
        request = Element("ComposeMail", command)
        request.add(Element("ComposeMail", "ClientId", text=secrets.token_hex(8)))
        source = Element("ComposeMail", "Source")
        source.add(Element("ComposeMail", "FolderId", text=str(fid)))
        source.add(Element("ComposeMail", "ItemId", text=str(mid)))
        request.add(source)
        request.add(Element("ComposeMail", "SaveInSentItems"))
        request.add(Element("ComposeMail", "Mime", data=mime))
        async with rec.window(name, relays=1), rec.request(command, len(mime)):
            await eas.send(command, request)
        del mime, request, source


async def eas_smartreply(rec: Recorder, http: aiohttp.ClientSession) -> None:
    await _eas_smart(rec, http, "SmartReply")


async def eas_smartforward(rec: Recorder, http: aiohttp.ClientSession) -> None:
    await _eas_smart(rec, http, "SmartForward")


async def ews_createitem_mac(rec: Recorder, http: aiohttp.ClientSession) -> None:
    """Mac Mail 844: CreateItem SendOnly (the MIME, its recipients beside it), then a SaveOnly copy
    of the same MIME into Sent Items."""
    ews = EwsClient(http, username=ALICE, password=PASSWORD[ALICE], base_url=BASE)
    for name, size in plan(rec):
        mime = message_mime(size, "Holiday photos")
        encoded = base64.b64encode(mime).decode("ascii")
        del mime
        send = (
            '<m:CreateItem MessageDisposition="SendOnly"><m:Items><t:Message>'
            f'<t:MimeContent CharacterSet="UTF-8">{encoded}</t:MimeContent>'
            f"<t:ToRecipients>{_mailbox_xml(CAROL, 'Carol')}</t:ToRecipients>"
            f"<t:CcRecipients>{_mailbox_xml(BOB, 'Bob')}</t:CcRecipients>"
            f"<t:From>{_mailbox_xml(ALICE, 'Alice')}</t:From>"
            "</t:Message></m:Items></m:CreateItem>"
        )
        copy = (
            '<m:CreateItem MessageDisposition="SaveOnly"><m:SavedItemFolderId>'
            '<t:DistinguishedFolderId Id="sentitems"/></m:SavedItemFolderId><m:Items><t:Message>'
            f'<t:MimeContent CharacterSet="UTF-8">{encoded}</t:MimeContent>'
            "</t:Message></m:Items></m:CreateItem>"
        )
        del encoded
        async with rec.window(name, relays=1):
            async with rec.request("CreateItem SendOnly", len(send)):
                _check_ews(await ews.call(send), "CreateItem SendOnly")
            del send
            async with rec.request("CreateItem SaveOnly copy", len(copy)):
                _check_ews(await ews.call(copy), "CreateItem SaveOnly")
            del copy


async def ews_senditem(rec: Recorder, http: aiohttp.ClientSession) -> None:
    ews = EwsClient(http, username=ALICE, password=PASSWORD[ALICE], base_url=BASE)
    found = await ews.call(
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>'
        '<t:AdditionalProperties><t:FieldURI FieldURI="item:Subject"/></t:AdditionalProperties>'
        '</m:ItemShape><m:ParentFolderIds><t:DistinguishedFolderId Id="drafts"/>'
        "</m:ParentFolderIds></m:FindItem>"
    )
    drafts: dict[str | None, Any] = {}
    for message in found.iter(f"{{{NS_T}}}Message"):
        item_id = message.find(f"{{{NS_T}}}ItemId")
        drafts[message.findtext(f"{{{NS_T}}}Subject")] = item_id
    for name, _size in plan(rec):
        item_id = drafts["Draft warm-up" if name == "warmup" else "Draft with photos"]
        send = (
            '<m:SendItem SaveItemToFolder="true"><m:ItemIds>'
            f'<t:ItemId Id="{item_id.get("Id")}" ChangeKey="{item_id.get("ChangeKey")}"/>'
            '</m:ItemIds><m:SavedItemFolderId><t:DistinguishedFolderId Id="sentitems"/>'
            "</m:SavedItemFolderId></m:SendItem>"
        )
        async with rec.window(name, relays=1), rec.request("SendItem", len(send)):
            _check_ews(await ews.call(send), "SendItem")


async def _items_by_subject(ews: EwsClient, folder: str) -> dict[str | None, str]:
    """``{subject: ItemId}`` of the items in a distinguished folder (the harness seeded them with
    subjects of their own)."""
    found = await ews.call(
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>'
        '<t:AdditionalProperties><t:FieldURI FieldURI="item:Subject"/></t:AdditionalProperties>'
        f'</m:ItemShape><m:ParentFolderIds><t:DistinguishedFolderId Id="{folder}"/>'
        "</m:ParentFolderIds></m:FindItem>"
    )
    items: dict[str | None, str] = {}
    for message in found.iter(f"{{{NS_T}}}Message"):
        item_id = message.find(f"{{{NS_T}}}ItemId")
        if item_id is not None:
            items[message.findtext(f"{{{NS_T}}}Subject")] = item_id.get("Id") or ""
    return items


async def ews_copyitem(rec: Recorder, http: aiohttp.ClientSession) -> None:
    """EWS CopyItem of a stored message into Sent Items: nothing is sent, and the copy is as large
    as the message and its files. The code of the later send path holds the write lock for 6.2 s at
    45 MiB, and a second writer meets its 5 s busy timeout (the copy goes from row to row and each
    piece walks the blob's page chain again)."""
    ews = EwsClient(http, username=ALICE, password=PASSWORD[ALICE], base_url=BASE)
    items = await _items_by_subject(ews, "inbox")
    for name, _size in plan(rec):
        item_id = items["Copy warm-up" if name == "warmup" else "Copy with photos"]
        copy = (
            '<m:CopyItem><m:ToFolderId><t:DistinguishedFolderId Id="sentitems"/></m:ToFolderId>'
            f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:CopyItem>'
        )
        async with rec.window(name, relays=0), rec.request("CopyItem", len(copy)):
            _check_ews(await ews.call(copy), "CopyItem")


def _update_item(item_id: str, directive: str) -> str:
    return (
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="SaveOnly">'
        f'<m:ItemChanges><t:ItemChange><t:ItemId Id="{item_id}"/><t:Updates>{directive}'
        "</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


_FLAG_DIRECTIVE = (
    '<t:SetItemField><t:FieldURI FieldURI="item:Flag"/><t:Message>'
    "<t:Flag><t:FlagStatus>Flagged</t:FlagStatus></t:Flag></t:Message></t:SetItemField>"
)
_READ_DIRECTIVE = (
    '<t:SetItemField><t:FieldURI FieldURI="message:IsRead"/><t:Message><t:IsRead>true</t:IsRead>'
    "</t:Message></t:SetItemField>"
)


async def ews_flag(rec: Recorder, http: aiohttp.ClientSession) -> None:
    """EWS UpdateItem of a stored message: a follow-up flag (the ``send`` window), then a read mark
    (``readmark``). Neither changes a byte of the message, and each makes SQLite read the row that
    holds it and rebuild its record (0.2 to 0.6 s of the lock, twice the message in memory, at
    45 MiB; a known limitation, not fixed)."""
    ews = EwsClient(http, username=ALICE, password=PASSWORD[ALICE], base_url=BASE)
    items = await _items_by_subject(ews, "inbox")
    for name, _size in plan(rec):
        item_id = items["Copy warm-up" if name == "warmup" else "Copy with photos"]
        flag = _update_item(item_id, _FLAG_DIRECTIVE)
        async with rec.window(name, relays=0), rec.request("UpdateItem flag", len(flag)):
            _check_ews(await ews.call(flag), "UpdateItem flag")
        if name != "warmup":
            read = _update_item(item_id, _READ_DIRECTIVE)
            async with (
                rec.window("readmark", relays=0),
                rec.request("UpdateItem IsRead", len(read)),
            ):
                _check_ews(await ews.call(read), "UpdateItem IsRead")


def _hard_delete(item_id: str) -> str:
    return (
        f'<m:DeleteItem DeleteType="HardDelete"><m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds>'
        "</m:DeleteItem>"
    )


async def delete_message(rec: Recorder, http: aiohttp.ClientSession) -> None:
    """EWS DeleteItem (HardDelete) of a message that two mailboxes hold: Alice deletes hers while
    Bob's copy holds the same bytes (the ``send`` window), then Bob deletes the last copy
    (``last-copy``). The row is freed and SQLite zeroes its pages inside the commit
    (``secure_delete``): the whole message is written again as zeros, at 45 MiB 107 MiB of the
    WAL (in the ``send`` window; the ``last-copy`` one writes the same over the file the first grew,
    and shows no growth)."""
    alice = EwsClient(http, username=ALICE, password=PASSWORD[ALICE], base_url=BASE)
    bob = EwsClient(http, username=BOB, password=PASSWORD[BOB], base_url=BASE)
    alices = await _items_by_subject(alice, "inbox")
    bobs = await _items_by_subject(bob, "inbox")
    for name, _size in plan(rec):
        subject = "Delete warm-up" if name == "warmup" else "Delete with photos"
        mine, theirs = _hard_delete(alices[subject]), _hard_delete(bobs[subject])
        if name == "warmup":
            async with rec.window(name, relays=0), rec.request("DeleteItem", len(mine)):
                _check_ews(await alice.call(mine), "DeleteItem")
                _check_ews(await bob.call(theirs), "DeleteItem")
            continue
        async with rec.window(name, relays=0), rec.request("DeleteItem", len(mine)):
            _check_ews(await alice.call(mine), "DeleteItem")
        async with rec.window("last-copy", relays=0), rec.request("DeleteItem", len(theirs)):
            _check_ews(await bob.call(theirs), "DeleteItem")


_FORM_TOKEN = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
_CSRF_META = re.compile(r'<meta name="csrf-token" content="([0-9a-f]+)">')


async def web_send(rec: Recorder, http: aiohttp.ClientSession) -> None:
    page = await (await http.get(f"{WEB}/signin")).text()
    token = _FORM_TOKEN.search(page)
    assert token, "no sign-in form"
    signed = await http.post(
        f"{WEB}/signin",
        data={"csrf_token": token.group(1), "username": ALICE, "password": PASSWORD[ALICE]},
        headers={"Origin": WEB},
        allow_redirects=False,
    )
    assert signed.status in (302, 303), f"sign-in answered {signed.status}"
    home = await (await http.get(f"{WEB}/")).text()
    meta = _CSRF_META.search(home)
    assert meta, "not signed in"
    headers = {"Origin": WEB, "X-CSRF-Token": meta.group(1)}
    for name, size in plan(rec):
        compose_id = secrets.token_hex(16)
        fields = {
            "compose_id": compose_id,
            "from": ALICE,
            "to": CAROL,
            "cc": BOB,
            "subject": "Holiday photos",
            "body": "<div>Photos attached.</div>",
        }
        saved = await (
            await http.post(f"{WEB}/mail/compose/save", data=fields, headers=headers)
        ).json()
        assert saved.get("ok"), saved
        mid, cn = saved["mid"], saved["cn"]
        files = photos(size)
        async with rec.window(f"{name}-upload", relays=0):
            for number, data in enumerate(files, start=1):
                form = aiohttp.FormData()
                form.add_field("compose_id", compose_id)
                form.add_field("mid", str(mid))
                form.add_field("cn", str(cn))
                form.add_field(
                    "file", data, filename=f"IMG_{number:04d}.jpg", content_type="image/jpeg"
                )
                async with rec.request(f"attach {number}", len(data)):
                    answer = await (
                        await http.post(f"{WEB}/mail/compose/attach", data=form, headers=headers)
                    ).json()
                assert answer.get("ok"), answer
                mid, cn = answer["mid"], answer["cn"]
                del form, data
        del files
        async with rec.window(name, relays=1), rec.request("compose/send", 0):
            sent = await (
                await http.post(
                    f"{WEB}/mail/compose/send",
                    data={**fields, "mid": str(mid), "cn": str(cn)},
                    headers=headers,
                )
            ).json()
        assert sent.get("sent"), sent


async def _smtp_submit(rec: Recorder, port: int) -> None:
    context = ssl.create_default_context(cafile=str(rec.paths.ca))
    for name, size in plan(rec):
        mime = message_mime(size, "Holiday photos")
        async with rec.window(name, relays=1), rec.request(f"SMTP AUTH :{port}", len(mime)):
            client = aiosmtplib.SMTP(
                hostname=LOOPBACK,
                port=port,
                start_tls=True,
                tls_context=context,
                timeout=900,
                local_hostname="alices-laptop.example.invalid",
            )
            await client.connect()
            await client.login(ALICE, PASSWORD[ALICE])
            await client.sendmail(ALICE, [CAROL, BOB], mime)
            await client.quit()
        del mime


async def smtp_msa(rec: Recorder, http: aiohttp.ClientSession) -> None:
    await _smtp_submit(rec, MSA_PORT)


async def smtp_auth25(rec: Recorder, http: aiohttp.ClientSession) -> None:
    await _smtp_submit(rec, SMTP_PORT)


async def _inbound(rec: Recorder, http: aiohttp.ClientSession, rule: str | None) -> None:
    if rule is not None:
        ews = EwsClient(http, username=BOB, password=PASSWORD[BOB], base_url=BASE)
        action = (
            f"<t:{rule}><t:Address><t:EmailAddress>{DAVE}</t:EmailAddress></t:Address></t:{rule}>"
        )
        _check_ews(
            await ews.call(
                "<m:UpdateInboxRules><m:Operations><t:CreateRuleOperation><t:Rule>"
                f"<t:DisplayName>{rule}</t:DisplayName><t:Priority>1</t:Priority>"
                f"<t:IsEnabled>true</t:IsEnabled><t:Actions>{action}</t:Actions>"
                "</t:Rule></t:CreateRuleOperation></m:Operations></m:UpdateInboxRules>"
            ),
            "UpdateInboxRules",
        )
    context = ssl.create_default_context(cafile=str(rec.paths.ca))
    for name, size in plan(rec):
        mime = build_mime(
            size,
            sender=f"Eve <{EVE}>",
            to=[f"Bob <{BOB}>"],
            subject=f"Photos from Eve ({name})",
            seed=3,
        )
        async with (
            rec.window(name, relays=0 if rule is None else 1),
            rec.request("inbound SMTP", len(mime)),
        ):
            client = aiosmtplib.SMTP(
                hostname=LOOPBACK,
                port=SMTP_PORT,
                start_tls=True,
                tls_context=context,
                timeout=900,
                local_hostname="mta.remote.invalid",
            )
            await client.connect()
            await client.sendmail(EVE, [BOB], mime)
            await client.quit()
        del mime


async def rule_forward(rec: Recorder, http: aiohttp.ClientSession) -> None:
    await _inbound(rec, http, "ForwardToRecipients")


async def rule_redirect(rec: Recorder, http: aiohttp.ClientSession) -> None:
    await _inbound(rec, http, "RedirectToRecipients")


async def inbound(rec: Recorder, http: aiohttp.ClientSession) -> None:
    await _inbound(rec, http, None)


async def eas_concurrent(rec: Recorder, http: aiohttp.ClientSession) -> None:
    """Two phones at once: a large SendMail from one, and from the other (a second later) a small
    SendMail and a FolderSync -- what the owner's other device does while a big send runs."""
    big = EasClient(
        http,
        username=ALICE,
        password=PASSWORD[ALICE],
        device_id="ApplSEND1A",
        device_type="iPhone",
        base_url=BASE,
    )
    other = EasClient(
        http,
        username=ALICE,
        password=PASSWORD[ALICE],
        device_id="ApplSEND1B",
        device_type="iPhone",
        base_url=BASE,
    )
    await other.folder_sync("0")  # its partnership exists before the window
    warm = message_mime(WARM_MIB, "warm-up")
    await big.send_mail(warm, client_id=secrets.token_hex(8), save_to_sent=True)
    large = message_mime(rec.attach_mib, "Holiday photos")
    small = message_mime(0, "Quick note", text="Running late.\n")
    outcomes: dict[str, str] = {}

    async def timed(name: str, coro) -> None:  # noqa: ANN001
        async with rec.request(name, 0) as entry:
            try:
                await coro
                outcomes[name] = "ok"
            except Exception as exc:  # noqa: BLE001 - the outcome is the measurement
                outcomes[name] = f"{type(exc).__name__}: {str(exc)[:120]}"
            entry["outcome"] = outcomes[name]

    async def later(coro, delay: float):  # noqa: ANN001, ANN202
        await asyncio.sleep(delay)
        await coro

    async with rec.window("send", relays=2) as window:
        await asyncio.gather(
            timed("large SendMail", big.send_mail(large, client_id=secrets.token_hex(8))),
            later(
                timed(
                    "small SendMail (2nd phone)",
                    other.send_mail(small, client_id=secrets.token_hex(8)),
                ),
                1.5,
            ),
            later(timed("FolderSync (2nd phone)", other.folder_sync("0")), 2.0),
        )
        window["relays"] = sum(
            1 for k in ("large SendMail", "small SendMail (2nd phone)") if outcomes.get(k) == "ok"
        )
    rec.extra["outcomes"] = outcomes


async def eas_two_large(rec: Recorder, http: aiohttp.ClientSession) -> None:
    """Two of the largest sends at once, from two phones, and the relay of both: the spec's "two of
    the largest sends and the relay at once" (§5). In the earlier code the second waits its turn (a
    body of 16 MiB or more is read when no other is in progress, and such a message is sent alone);
    in the later code both run (the front door lets two bodies in, and each message takes one
    of the two slots). The second phone starts a second after the first. Whether the two were inside
    their slots together is the ``slots`` column of ``analyze.py`` (README, "Two sends at once")."""
    first = EasClient(
        http,
        username=ALICE,
        password=PASSWORD[ALICE],
        device_id="ApplSEND1A",
        device_type="iPhone",
        base_url=BASE,
    )
    second = EasClient(
        http,
        username=ALICE,
        password=PASSWORD[ALICE],
        device_id="ApplSEND1B",
        device_type="iPhone",
        base_url=BASE,
    )
    await second.folder_sync("0")  # its partnership exists before the window
    warm = message_mime(WARM_MIB, "warm-up")
    await first.send_mail(warm, client_id=secrets.token_hex(8), save_to_sent=True)
    one = message_mime(rec.attach_mib, "Holiday photos")
    two = message_mime(rec.attach_mib, "More holiday photos")
    outcomes: dict[str, str] = {}

    async def timed(name: str, coro) -> None:  # noqa: ANN001
        async with rec.request(name, 0) as entry:
            try:
                await coro
                outcomes[name] = "ok"
            except Exception as exc:  # noqa: BLE001 - the outcome is the measurement
                outcomes[name] = f"{type(exc).__name__}: {str(exc)[:120]}"
            entry["outcome"] = outcomes[name]

    async def later(coro, delay: float):  # noqa: ANN001, ANN202
        await asyncio.sleep(delay)
        await coro

    names = ("large SendMail (1st phone)", "large SendMail (2nd phone)")
    async with rec.window("send", relays=2) as window:
        await asyncio.gather(
            timed(
                names[0], first.send_mail(one, client_id=secrets.token_hex(8), save_to_sent=True)
            ),
            later(
                timed(
                    names[1],
                    second.send_mail(two, client_id=secrets.token_hex(8), save_to_sent=True),
                ),
                1.0,
            ),
        )
        window["relays"] = sum(1 for k in names if outcomes.get(k) == "ok")
    rec.extra["outcomes"] = outcomes


SCENARIOS = {
    fn.__name__: fn
    for fn in (
        eas_sendmail,
        eas_smartreply,
        eas_smartforward,
        ews_createitem_mac,
        ews_senditem,
        web_send,
        smtp_msa,
        smtp_auth25,
        rule_forward,
        rule_redirect,
        inbound,
        eas_concurrent,
        eas_two_large,
        ews_copyitem,
        ews_flag,
        delete_message,
    )
}


async def main() -> int:
    scenario, attach_mib, root, pid = (
        sys.argv[1],
        float(sys.argv[2]),
        Path(sys.argv[3]),
        int(sys.argv[4]),
    )
    paths = Paths(root)
    rec = Recorder(scenario, attach_mib, paths, pid)
    context = ssl.create_default_context(cafile=str(paths.ca))
    error = None
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(ssl=context),
        timeout=aiohttp.ClientTimeout(total=900),
        cookie_jar=aiohttp.CookieJar(unsafe=True),
    ) as http:
        try:
            await SCENARIOS[scenario](rec, http)
        except Exception as exc:  # noqa: BLE001 - recorded with the run
            error = f"{type(exc).__name__}: {str(exc)[:500]}"
    rec.save({"error": error, "mailboxes": mailbox_ids(paths)})
    print(json.dumps({"scenario": scenario, "attach_mib": attach_mib, "error": error}))
    return 0 if error is None else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
