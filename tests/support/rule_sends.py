"""What the caller of a delivery does after its commit, for the tests that deliver by hand.

A rule's forward, redirect or reply is recorded by the delivery as a ``composing`` outbound row and
composed after the delivery's transaction commits (``pyexchangeserver.pendingsend``): inbound
SMTP, an authenticated submission and the EAS and EWS sends do it themselves. A test that calls
``deliver()`` inside ``session_scope`` and then reads the outbound row is such a caller, so it
settles the delivery first: :func:`settle_rule_sends` commits
what the session's transaction did and composes what its rules recorded, as the caller would, and
the session goes on (its next statement begins a new transaction that sees the composed row).
"""

from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.pendingsend import compose_pending_sends


def settle_rule_sends(
    session: Session, factory: sessionmaker[Session], *, config: Config | None = None
) -> None:
    """Commit ``session``'s transaction, then compose and queue the sends it recorded."""
    session.commit()
    compose_pending_sends(factory, session, config=config)
