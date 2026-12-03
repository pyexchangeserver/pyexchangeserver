"""The DMARC reports of one domain, for the Domains panel: the same data as
``pyexchange-admin dmarc-report`` (:mod:`pyexchangeserver.dmarc_reports`), kept to this domain.

The mailbox is ``dmarc-reports@<domain>`` when it exists, else the one the command line would use
(``PYEXCHANGE_DMARC_REPORT_ADDRESS``, or the only ``dmarc-reports@`` user). Reading goes through
the read-only factory and stores nothing. This module also re-exports the report types the page
shows (the web may import ``adminops`` but not ``dmarc_reports`` itself).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session, sessionmaker

from .. import dmarc_reports as dr
from ..config import Config
from . import accounts
from .audit import Actor

Policy = dr.Policy
Source = dr.Source
Summary = dr.Summary
reverse_name = dr.reverse_name
RECEIVE_SLACK = dr.RECEIVE_SLACK
REPORT_LOCAL = "dmarc-reports"


def mailbox_address(domain: str) -> str:
    return f"{REPORT_LOCAL}@{domain}"


def find_mailbox(factory: sessionmaker[Session], config: Config, domain: str) -> str | None:
    """This domain's report mailbox, else the one the command line would use."""
    return dr.find_report_mailbox(factory, mailbox_address(domain)) or dr.find_report_mailbox(
        factory, config.dmarc_report_address
    )


class Read:
    """What one reading found: nothing (``mailbox`` is ``None``), or a summary of this domain."""

    def __init__(
        self, mailbox: str | None, summary: dr.Summary | None, unusable: int, text: str
    ) -> None:
        self.mailbox = mailbox
        self.summary = summary
        self.unusable = unusable
        self.text = text


def read_reports(
    read_factory: sessionmaker[Session],
    config: Config,
    domain: str,
    days: int,
    lookup: Callable[[str], str | None],
) -> Read:
    """Collect, keep this domain's reports, summarise, name the sources. Blocking."""
    address = find_mailbox(read_factory, config, domain)
    if address is None:
        return Read(None, None, 0, "")
    now = datetime.now(UTC)
    since = now - timedelta(days=days) - dr.RECEIVE_SLACK
    collected = dr.collect(read_factory, address, since=since)
    mine = [r for r in collected.reports if r.policy.domain.strip().lower() == domain]
    summary = dr.summarize(mine, days=days, now=now, skipped=collected.unusable)
    dr.resolve_names(summary, lookup)
    return Read(address, summary, collected.unusable, dr.render_text(summary, mailbox=address))


def create_mailbox(session: Session, domain: str, actor: Actor) -> str | None:
    """Make ``dmarc-reports@<domain>``, a mailbox that only receives mail. ``None`` on success,
    else the reason in plain words."""
    try:
        accounts.create_account(
            session, address=mailbox_address(domain), kind=accounts.KIND_NO_LOGIN, actor=actor
        )
    except accounts.AccountError as error:
        session.rollback()
        return str(error)
    return None
