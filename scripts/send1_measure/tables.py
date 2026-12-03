"""Markdown tables for the plan, from ``summary.jsonl`` (``analyze.py``). Not product code."""

from __future__ import annotations

import json
import sys
from pathlib import Path

LABEL = {
    "eas_sendmail": "EAS SendMail",
    "eas_smartreply": "EAS SmartReply",
    "eas_smartforward": "EAS SmartForward",
    "ews_createitem_mac": "EWS CreateItem (the Mac's pair)",
    "ews_senditem": "EWS SendItem (a stored draft)",
    "web_send": "Web Send",
    "smtp_msa": "SMTP submission (587)",
    "smtp_auth25": "SMTP AUTH on 25 (the scanner)",
    "rule_forward": "Rule forward (inbound + ForwardToRecipients)",
    "rule_redirect": "Rule redirect (inbound + RedirectToRecipients)",
    "inbound": "Inbound delivery, no rule",
    "ews_copyitem": "EWS CopyItem (a stored message)",
    "ews_flag": "EWS UpdateItem (a follow-up flag)",
    "delete_message": "EWS DeleteItem (one of two copies)",
}
ORDER = list(LABEL)
#: The windows after the ``send`` one that a scenario measures: a read mark after the flag, the
#: delete of the last copy after the delete of one of two.
LATER = {"readmark": "a read mark", "last-copy": "the last copy"}


def fmt(value: object, digits: int = 1) -> str:
    if value is None:
        return "–"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def slots(r: dict) -> str:
    """The large-send slots of a window (``analyze.slot_numbers``): the most large messages inside
    their slots at once / the slots taken / the takes that waited. ``2/2/0`` is two inside together;
    ``1/2/1`` one after the other. A run from before the numbers existed has none."""
    if "slots_max" not in r:
        return "–"
    return f"{r['slots_max']}/{len(r['slot_sizes_mib'])}/{r['slot_waits']}"


def main() -> int:
    rows = [
        json.loads(line)
        for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    sends = [r for r in rows if r.get("window") == "send" and not r.get("missing")]
    uploads = {
        (r["scenario"], r["attach_mib"]): r for r in rows if r.get("window") == "send-upload"
    }
    sends.sort(
        key=lambda r: (
            ORDER.index(r["scenario"]) if r["scenario"] in ORDER else 99,
            r["attach_mib"],
        )
    )
    print(
        "| Path | Photos (MiB) | Message (MiB) | Peak memory (MiB) | × message | Reply (s) | "
        "Longest lock (s) | Other writer's wait (s) | Full parses | Written to the database (MiB) "
        "| CPU (s) | Large sends inside at once / taken / waited |"
    )
    print("|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|")
    for r in sends:
        if r.get("error"):
            print(
                f"| {LABEL.get(r['scenario'], r['scenario'])} | {r['attach_mib']:g} | "
                f"refused: {r['error'][:60]} ||||||||||"
            )
            continue
        reply = sum(q["s"] for q in r["requests"]) if r["requests"] else r["reply_s"]
        print(
            f"| {LABEL.get(r['scenario'], r['scenario'])} | {r['attach_mib']:g} | "
            f"{fmt(r['mime_mib'])} | {fmt(r['peak_mib'], 0)} | {fmt(r['peak_x_mime'])} | "
            f"{fmt(reply)} | {fmt(r['lock_hold_max_s'])} | {fmt(r['other_writer_wait_max_s'])} | "
            f"{r['full_parses']} | {fmt(r['blob_write_mib'], 0)} | {fmt(r['cpu_s'])} | "
            f"{slots(r)} |"
        )
    if uploads:
        print()
        print(
            "| Web upload of the photos (before Send) | Photos (MiB) | Peak memory (MiB) | "
            "Longest lock (s) | Written (MiB) |"
        )
        print("|---|--:|--:|--:|--:|")
        for (scenario, size), r in sorted(uploads.items(), key=lambda kv: kv[0][1]):
            print(
                f"| {LABEL.get(scenario, scenario)} | {size:g} | {fmt(r['peak_mib'], 0)} | "
                f"{fmt(r['lock_hold_max_s'])} | {fmt(r['blob_write_mib'], 0)} |"
            )
    later = [r for r in rows if r.get("window") in LATER and not r.get("missing")]
    printable = [*sends, *later]
    if printable:
        # Where the bytes went, by table (``blob_data`` is the shared store's), and the WAL they
        # made: the figures a change to how a message is stored is judged by.
        print()
        print(
            "| Path | Window | Photos (MiB) | Longest lock (s) | WAL growth (MiB) | "
            "Blobs by table (MiB) |"
        )
        print("|---|---|--:|--:|--:|---|")
        for r in printable:
            by_table = r.get("blob_write_by_table_mib") or {}
            into = ", ".join(f"{table} {mib}" for table, mib in by_table.items()) or "–"
            window = LATER.get(r["window"], r["window"])
            print(
                f"| {LABEL.get(r['scenario'], r['scenario'])} | {window} | {r['attach_mib']:g} | "
                f"{fmt(r.get('lock_hold_max_s'))} | {fmt(r.get('wal_growth_mib'))} | {into} |"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
