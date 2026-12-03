"""Turn the runs of ``run.py`` into numbers. Not product code.

``python analyze.py <out dir>`` writes ``<out dir>/summary.jsonl`` and prints a table.
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
from pathlib import Path
from typing import Any

MiB = 1024 * 1024


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            with contextlib.suppress(json.JSONDecodeError):  # a line cut by a kill
                rows.append(json.loads(line))
    return rows


_WRITTEN_TABLE = re.compile(
    r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE(?:\s+OR\s+\w+)?|blobio(?:\s+copy)?)\s+[\"`]?(\w+)",
    re.IGNORECASE,
)


def table_of(event: dict) -> str:
    """The table the bytes of an ``sql`` event went to: the ``table`` the probe recorded, else the
    one its statement names (``INSERT INTO item``, ``blobio attachment``: the events of a run from
    before the probe recorded it), else ``?``. ``blob_data``, the shared store's table, is a table
    like the others."""
    table = event.get("table")
    if table:
        return str(table)
    found = _WRITTEN_TABLE.match(event.get("stmt", ""))
    return found.group(1) if found else "?"


def written_by_table(sql: list[dict]) -> dict[str, float]:
    """``{table: MiB}`` of the bytes the ``sql`` events of a window wrote, the tables written to
    only, in alphabetical order."""
    totals: dict[str, int] = {}
    for e in sql:
        table = table_of(e)
        totals[table] = totals.get(table, 0) + e["n"]
    return {table: round(n / MiB, 1) for table, n in sorted(totals.items())}


def innermost_at(calls: list[dict], when: float) -> list[str]:
    active = [c for c in calls if c["t"] <= when <= c["t"] + c["dur"]]
    active.sort(key=lambda c: c["dur"])
    return [c["fn"] for c in active[:4]]


#: A take of a large-send slot that took this long (s) waited for it: a free slot is had in
#: microseconds, a thread that is merely slow to be scheduled in milliseconds.
SLOT_WAIT_S = 0.05


def slot_numbers(events: list[dict], t0: float, t1: float) -> dict:
    """The large-send slots (``server_probe._hook_slots``) in a window: the most large messages
    inside their slots at once (``slots_max``), the sizes of the messages that got a slot
    (``slot_sizes_mib``), how many waited for one (``slot_waits``) and the longest wait, and how
    many went ahead without a slot (``slot_without``).

    The count runs from the start of the run, so that a slot taken before the window and given back
    in it is counted inside it. Two huge sends inside at once is ``slots_max`` 2 with both sizes
    huge; one after the other is 1.
    """
    inside = most = 0
    sizes: list[float] = []
    waits: list[float] = []
    without = 0
    for event in sorted((e for e in events if e["ev"] == "slot"), key=lambda e: e["t"]):
        in_window = t0 <= event["t"] <= t1
        if event["what"] == "give":
            inside -= 1
            continue
        waited = event["t"] - event.get("asked", event["t"])
        if event["held"]:
            inside += 1
        if in_window:
            most = max(most, inside)
            if event["held"]:
                sizes.append(round(event["n"] / MiB, 1))
            else:
                without += 1
            if waited >= SLOT_WAIT_S:
                waits.append(waited)
    return {
        "slots_max": most,
        "slot_sizes_mib": sizes,
        "slot_waits": len(waits),
        "slot_wait_max_s": round(max(waits), 2) if waits else 0,
        "slot_without": without,
    }


def slots(row: dict) -> str:
    """``slots_max/taken/waited`` for the table: ``2/2/0``."""
    return f"{row['slots_max']}/{len(row['slot_sizes_mib'])}/{row['slot_waits']}"


def into(row: dict) -> str:
    """Where the blobs of a window went, for the table: ``item 123.2, attachment 90.0``."""
    by_table = row.get("blob_write_by_table_mib") or {}
    return ", ".join(f"{table} {mib}" for table, mib in by_table.items()) or "-"


def window_metrics(
    window: dict, events: list[dict], locks: list[dict], following: float | None = None
) -> dict:
    """The numbers of one window; ``following`` is when the next window of the run starts."""
    t0, t1 = window["t0"], window["t1"]
    inside = [e for e in events if t0 <= e.get("t", 0) <= t1]
    parses = [e for e in inside if e["ev"] == "parse"]
    mime = max((e["n"] for e in parses), default=0)
    full = [e for e in parses if not e["hdr"] and e["n"] >= 0.5 * mime] if mime else []
    serial = [e for e in inside if e["ev"] == "serialize" and mime and e["n"] >= 0.5 * mime]
    decodes = [e for e in inside if e["ev"] == "decode" and e.get("how") in ("payload", "lean")]
    sql = [e for e in inside if e["ev"] == "sql"]
    trims = [e for e in inside if e["ev"] == "trim"]
    # The allocator trim comes TRIM_DELAY after the last large slot goes back:
    # how long before the window's end each started (the ones after it, up to the next window or
    # 10 s). Negative: the window had ended, and the trim is in none of its numbers.
    late = t1 + 10 if following is None else min(following, t1 + 10)
    trim_margin = [
        round(t1 - e["t"], 2) for e in events if e["ev"] == "trim" and t0 <= e["t"] <= late
    ]
    calls = [e for e in inside if e["ev"] == "call"]
    txns = [e for e in events if e["ev"] == "txn" and e["rel"] >= t0 and e["acq"] <= t1]
    holds = sorted(((e["rel"] - e["acq"], e) for e in txns), key=lambda x: -x[0])
    waits = [e["wait"] for e in locks if e["ev"] == "wait" and t0 <= e["t"] <= t1]
    rss = [e for e in inside if e["ev"] == "rss"]
    peak_sample = max(rss, key=lambda e: e["rss"]) if rss else None
    t_reply = window.get("t_reply", t1)
    until_reply = [e["rss"] for e in rss if e["t"] <= t_reply]
    relayed = window.get("relayed", [])
    requests = window.get("requests", [])
    longest = holds[0][1] if holds else None
    return {
        "window": window["name"],
        "mime_mib": round(mime / MiB, 2),
        "peak_mib": round((window["hwm"] - window["rss0"]) / MiB, 1),
        "peak_x_mime": round((window["hwm"] - window["rss0"]) / mime, 1) if mime else None,
        "after_mib": round((window["rss1"] - window["rss0"]) / MiB, 1),
        "peak_until_reply_mib": round((max(until_reply) - window["rss0"]) / MiB, 1)
        if until_reply
        else None,
        "rss0_mib": round(window["rss0"] / MiB, 1),
        "hwm_mib": round(window["hwm"] / MiB, 1),
        "reply_s": round(window.get("t_reply", t1) - t0, 2),
        "requests": [
            {"name": r["name"], "s": round(r["t1"] - r["t0"], 2), "bytes": r["bytes"]}
            for r in requests
        ],
        "relay_s": round(max((r["t"] for r in relayed), default=t1) - t0, 2) if relayed else None,
        "relayed": [
            {"n": r["n"], "dkim": r["dkim"], "arc": r["arc"], "rcpt": r["rcpt"]} for r in relayed
        ],
        "lock_hold_max_s": round(holds[0][0], 2) if holds else 0,
        "lock_hold_by": (
            longest["stack"][-1]
            if longest and longest["stack"]
            else (longest["at"] if longest else None)
        ),
        "lock_commit_s": round(longest["commit"], 2) if longest else None,
        "lock_hold_sum_s": round(sum(h for h, _ in holds), 2),
        "txns": len(holds),
        "other_writer_wait_max_s": round(max(waits), 2) if waits else 0,
        "other_writer_waits_over_5s": sum(1 for w in waits if w > 5),
        "full_parses": len(full),
        "header_parses": sum(1 for e in parses if e["hdr"]),
        "parse_s": round(sum(e["dur"] for e in full), 2),
        "serializations": len(serial),
        "attachment_decodes": len(decodes),
        "blob_write_mib": round(sum(e["n"] for e in sql) / MiB, 1),
        "blob_writes": [f"{table_of(e)}:{round(e['n'] / MiB, 1)}" for e in sql],
        "blob_write_by_table_mib": written_by_table(sql),
        "wal_growth_mib": round((window["wal1"] - window["wal0"]) / MiB, 1),
        "cpu_s": round(window["cpu1"] - window["cpu0"], 2),
        "trims": len(trims),
        "trim_s": round(sum(e["dur"] for e in trims), 3),
        "trim_released_mib": round(sum(e["rss0"] - e["rss1"] for e in trims) / MiB, 1),
        "trim_margin_s": trim_margin,
        "peak_at_s": round(peak_sample["t"] - t0, 2) if peak_sample else None,
        "peak_in": innermost_at(calls, peak_sample["t"]) if peak_sample else [],
        "parse_sites": sorted({e["at"] for e in full}),
        "relay_timeout": window.get("relay_timeout", False),
        **slot_numbers(events, t0, t1),
    }


def main() -> int:
    out = Path(sys.argv[1])
    runs = load_jsonl(out / "runs.jsonl")
    summary: list[dict[str, Any]] = []
    notes: list[str] = []
    for run in runs:
        root = Path(run["root"])
        result_path = root / "client-result.json"
        base = {
            "scenario": run["scenario"],
            "attach_mib": run["attach_mib"],
            "server_rc": run.get("server_rc"),
            "client_rc": run.get("client_rc"),
            "server_alive": run.get("server_alive"),
            "harness_error": run.get("error"),
        }
        if not result_path.exists():
            summary.append(
                {**base, "missing": True, "client_err": run.get("client_err", "")[-800:]}
            )
            continue
        result = json.loads(result_path.read_text(encoding="utf-8"))
        base["error"] = result.get("error")
        events = load_jsonl(root / "server-events.jsonl")
        locks = load_jsonl(root / "lockprobe.jsonl")
        for event in events:
            if event["ev"] == "note":  # a switch that was on, a step the code does not have
                listed = f": {', '.join(event['items'])}" if event.get("items") else ""
                notes.append(
                    f"note {run['scenario']}-{run['attach_mib']:g}: {event['what']}{listed}"
                )
        windows = [w for w in result["windows"] if "hwm" in w]
        for index, window in enumerate(windows):
            following = windows[index + 1]["t0"] if index + 1 < len(windows) else None
            summary.append({**base, **window_metrics(window, events, locks, following)})
    with open(out / "summary.jsonl", "w", encoding="utf-8") as handle:
        for row in summary:
            handle.write(json.dumps(row) + "\n")
    # ``slots``: the most large messages inside their slots at once / the slots taken / the takes
    # that waited for one (2/2/0: two were inside together, neither waited; 1/2/1: one after the
    # other). The sizes are in ``summary.jsonl`` (``slot_sizes_mib``). ``blobs`` is the MiB written
    # to the database as blobs, and ``wal`` the growth of the WAL file; ``into`` says where the
    # blobs went, by table (``blob_data`` is the shared store's, once the code has one).
    header = (
        f"{'scenario':<20}{'att':>5}{'win':>14}{'mime':>7}{'peak':>8}{'xMIME':>7}{'reply':>7}"
        f"{'relay':>7}{'hold':>7}{'wait':>7}{'>5s':>4}{'parse':>6}{'ser':>4}{'blobs':>7}"
        f"{'wal':>7}{'cpu':>6}{'slots':>8}  peak in; into"
    )
    print(header)
    for row in summary:
        if row.get("missing"):
            print(
                f"{row['scenario']:<20}{row['attach_mib']:>5g}  MISSING rc={row.get('server_rc')} "
                f"{row.get('harness_error')} {row.get('client_err', '')[-200:]}"
            )
            continue
        print(
            f"{row['scenario']:<20}{row['attach_mib']:>5g}{row['window']:>14}{row['mime_mib']:>7}"
            f"{row['peak_mib']:>8}{str(row['peak_x_mime']):>7}{row['reply_s']:>7}"
            f"{str(row['relay_s']):>7}{row['lock_hold_max_s']:>7}{row['other_writer_wait_max_s']:>7}"
            f"{row['other_writer_waits_over_5s']:>4}{row['full_parses']:>6}{row['serializations']:>4}"
            f"{row['blob_write_mib']:>7}{row['wal_growth_mib']:>7}{row['cpu_s']:>6}"
            f"{slots(row):>8}  {','.join(row['peak_in'][:2])}; {into(row)}"
            f"{'  ERROR ' + str(row.get('error')) if row.get('error') else ''}"
        )
    for note in notes:
        print(note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
