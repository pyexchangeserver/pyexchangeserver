"""Building the Dashboard's health summary and launch checklist."""

from __future__ import annotations

from ....adminops.helperclient import ServerStatus
from ....adminops.launch import LaunchFacts
from .health_report import Report
from .views import HealthSummary, LaunchItem

_BAD = {"warn", "bad"}


def health_summary(report: Report) -> HealthSummary:
    problems = [c.title for c in report.checks if c.status in _BAD]
    if report.monitor.failing:
        problems.append(f"The monitor reports {len(report.monitor.failing)} failing check(s)")
    return HealthSummary(report.status, tuple(problems), report.helper_present)


def launch_items(
    facts: LaunchFacts, status: ServerStatus | None, *, own_alerts: bool | None = None
) -> list[LaunchItem]:
    """``own_alerts``: whether a container can send alerts, which it does without a helper; ``None``
    outside of one, where the helper knows."""

    def judged(done: bool) -> str:
        return "done" if done else "todo"

    unknown = "needs the helper, which is not running"
    if own_alerts is not None:
        unknown = "they run in a container of their own, which this page cannot see"
    backups = bool(status and status.configured.get("s3") and status.configured.get("ssec_key"))
    backups = backups and bool(status and status.services.get("litestream") == "active")
    alerts = own_alerts
    if alerts is None and status is not None:
        alerts = bool(status.configured.get("ntfy"))
    return [
        LaunchItem(
            "Publish MX, last",
            "Domains",
            "/admin/domains",
            judged(facts.mx_published),
            "" if facts.domains else "add a domain first",
        ),
        LaunchItem(
            "Receive a test message", "Domains", "/admin/domains", judged(facts.inbound_arrived)
        ),
        LaunchItem("Send a test message", "Domains", "/admin/domains", judged(facts.outbound_sent)),
        LaunchItem("Create the first users", "Users", "/admin/users", judged(facts.people > 0)),
        LaunchItem(
            "Turn on backups",
            "Backups",
            "/admin/backups",
            "unknown" if status is None else judged(backups),
            unknown if status is None else "",
        ),
        LaunchItem(
            "Set up alerts",
            "Backups",
            "/admin/backups",
            "unknown" if alerts is None else judged(alerts),
            unknown if alerts is None else "",
        ),
    ]
