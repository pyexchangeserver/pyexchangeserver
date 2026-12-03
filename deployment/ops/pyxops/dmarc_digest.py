"""Weekly DMARC digest to the owner's phone.

    python -m pyxops.dmarc_digest [--days 7] [--dry-run]     # what pyx-dmarc-digest.timer runs

The domain's ``_dmarc`` record asks the big receivers for a daily aggregate report; they land in a
mailbox nobody reads (``dmarc-reports@<domain>``). This asks the deployed app to summarise the last
week (``pyexchange-admin dmarc-report --json`` -- the parser, the reading of the mailbox and the
alignment verdicts live in the app, ``pyexchangeserver.dmarc_reports``, and are tested there) and
sends ONE short ntfy message:

* all aligned    -> "N messages from M reporters, 100% passed DMARC";
* some failing   -> high priority, the failing sources (address, reverse name, count) -- these are
  hosts that sent mail claiming to be the domain without passing SPF or DKIM alignment: a forgotten
  server, a forwarder, or a spoofer;
* nothing arrived -> says so (the first week after the ``rua=`` record is published, or a record
  that is wrong).

No message content is ever in the digest, only counts, sender addresses and reporter names (reports
contain nothing else). ``--dry-run`` prints the message and sends and records nothing. A failing
run alerts once ("DMARC digest FAILED") and exits 1; every outcome is recorded in
``<state_dir>/last_dmarc_digest.json`` like the other timer jobs.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .common import (
    Completed,
    Redactor,
    Settings,
    app_env,
    load_secrets,
    log,
    record_job,
    run,
    send_ntfy,
)

Runner = Callable[..., Completed]
Sender = Callable[..., bool]

#: Failing sources named in the message (the full list is one command away).
MAX_SOURCES_SHOWN = 3
MAX_REPORTERS_SHOWN = 3


def run_report(settings: Settings, days: int, runner: Runner = run) -> Completed:
    """``pyexchange-admin dmarc-report --json`` against the live database, with the server's env
    (``PYEXCHANGE_DATABASE_URL`` and, if set, ``PYEXCHANGE_DMARC_REPORT_ADDRESS``)."""
    admin = settings.app_dir / ".venv" / "bin" / "pyexchange-admin"
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": os.environ.get("HOME") or str(Path.home()),
    }
    env.update({k: v for k, v in app_env(settings).items() if k.startswith("PYEXCHANGE_")})
    return runner(
        [str(admin), "dmarc-report", "--json", "--days", str(days)],
        timeout=300,
        env=env,
        cwd=settings.app_dir,
    )


def _reporters(data: dict[str, Any]) -> str:
    shown = [f"{r['org']} {r['messages']}" for r in data.get("reporters", [])[:MAX_REPORTERS_SHOWN]]
    extra = len(data.get("reporters", [])) - MAX_REPORTERS_SHOWN
    return ", ".join(shown) + (f" +{extra} more" if extra > 0 else "")


def _percent(part: int, whole: int) -> str:
    return f"{100.0 * part / whole:.1f}%" if whole else "n/a"


def _per_domain(data: dict[str, Any]) -> str:
    """``"example.org 120 (100.0%), example.net 8 (87.5%, p=none)"`` when more than one domain
    reported, else an empty string (a single-domain digest reads as it always did)."""
    by_domain = data.get("by_domain") or {}
    if len(by_domain) < 2:
        return ""
    parts = []
    for name, totals in sorted(by_domain.items()):
        messages = int(totals.get("messages", 0))
        policy = (totals.get("policy") or {}).get("p") or "?"
        parts.append(
            f"{name} {messages} ({_percent(int(totals.get('dmarc_pass', 0)), messages)}, "
            f"p={policy})"
        )
    return " Per domain: " + ", ".join(parts) + "."


def build_message(data: dict[str, Any]) -> tuple[str, str, str, str]:
    """``(title, message, priority, tags)`` for the summary ``data`` (the app's JSON)."""
    days = int(data.get("days", 7))
    domains = ", ".join(data.get("domains") or []) or "the domain"
    messages = int(data.get("messages", 0))
    reports = int(data.get("reports", 0))
    failing = data.get("failing", {})
    failed = int(failing.get("messages", 0))
    policy = data.get("policy") or {}
    p = policy.get("p") or "?"
    if reports == 0:
        return (
            "[pyx] DMARC weekly: no reports",
            f"No DMARC reports arrived for the last {days} days. Normal in the first days after "
            "the _dmarc record got rua=; otherwise check the record and the report mailbox.",
            "low",
            "email",
        )
    count = len(data.get("reporters", []))
    head = (
        f"{messages} messages from {count} reporter{'' if count == 1 else 's'} in {days} days "
        f"({_reporters(data)}); policy p={p}.{_per_domain(data)}"
    )
    if failed == 0:
        passed = int(data.get("dmarc_pass", messages))
        return (
            "[pyx] DMARC weekly: all aligned",
            f"{head} {_percent(passed, messages)} passed DMARC (SPF aligned "
            f"{_percent(int(data.get('spf_aligned', 0)), messages)}, DKIM aligned "
            f"{_percent(int(data.get('dkim_aligned', 0)), messages)}).",
            "default",
            "white_check_mark",
        )
    sources = failing.get("sources", [])
    named = []
    for source in sources[:MAX_SOURCES_SHOWN]:
        name = source["ip"] + (f" ({source['rdns']})" if source.get("rdns") else "")
        named.append(f"{name} x{source['messages']}")
    more = len(sources) - MAX_SOURCES_SHOWN
    return (
        f"[pyx] DMARC weekly: {failed} failing",
        f"{head} {failed} of {messages} ({_percent(failed, messages)}) failed DMARC for {domains}: "
        + "; ".join(named)
        + (f" +{more} more" if more > 0 else "")
        + ". Run: pyexchange-admin dmarc-report",
        "high",
        "warning",
    )


def run_digest(
    settings: Settings,
    *,
    days: int = 7,
    runner: Runner = run,
    send: Sender = send_ntfy,
    dry_run: bool = False,
) -> int:
    secrets = load_secrets(settings)
    redact = Redactor(secrets.values())
    done = run_report(settings, days, runner)
    data: Any = None
    if done.ok:
        try:
            data = json.loads(done.stdout)
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except ValueError:
            data = None
    if data is None:
        reason = (done.stderr or done.stdout or f"exit {done.returncode}").strip().splitlines()
        last = reason[-1][:160] if reason else ""
        detail = redact(f"dmarc-report exit {done.returncode}: {last}")
        log(f"DMARC digest FAILED: {detail}", redact=redact)
        if dry_run:
            return 1
        record_job(settings, "last_dmarc_digest", ok=False, detail=detail)
        send(
            secrets.ntfy_url,
            "[pyx] DMARC digest FAILED",
            f"The weekly DMARC summary could not be made: {detail}",
            priority="default",
            tags="warning",
            redact=redact,
        )
        return 1
    title, message, priority, tags = build_message(data)
    if dry_run:
        print(f"{title}\n{message}\n(priority {priority}; not sent)")
        return 0
    sent = send(secrets.ntfy_url, title, message, priority=priority, tags=tags, redact=redact)
    detail = f"{title}: {data.get('reports', 0)} reports, {data.get('messages', 0)} messages" + (
        "" if sent else " (ntfy NOT delivered)"
    )
    log(f"DMARC digest {'sent' if sent else 'NOT sent'}: {detail}", redact=redact)
    record_job(settings, "last_dmarc_digest", ok=sent, detail=detail)
    return 0 if sent else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyxops.dmarc_digest")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--dry-run", action="store_true", help="print the message, send nothing")
    args = parser.parse_args(argv)
    return run_digest(Settings.from_env(), days=max(1, args.days), dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
