"""Post-commit change publication: tell the long-polls a mailbox changed.

A held EAS Ping (and an open EWS GetStreamingEvents) answers as soon as something it watches
changes. Before this module the only thing that woke them was the SMTP delivery path, so an edit
made over EWS or another phone waited for the 30 s safety poll. The
fix lives where every write ends -- the transaction commit:

* every mutation allocates a change number (:mod:`.ids`, the invariant the whole sync design
  rests on), and :func:`~.ids.allocate_change_numbers` calls :func:`note_mailbox_change`;
* the session remembers which mailboxes it changed, **per (savepoint) transaction**, so work a
  rolled-back SAVEPOINT undid is forgotten with it;
* when -- and only when -- the OUTERMOST transaction commits, the mailbox ids are handed to the
  listeners registered with :func:`add_commit_listener`. A rollback, a failed commit, or a
  session closed with work pending publishes nothing.

What is published is only "mailbox N changed" (the key :func:`mailbox_changed_key`). Waiters
re-derive WHAT changed with their own, precise queries against the change-stamped rows -- the
same no-event-log design the sync engine and the EWS notifications use -- so this adds no
bookkeeping to the write path beyond one set insertion per allocation, and a wake that finds
nothing new costs the waiter one cheap query.

Listeners run on the committing thread (the store work normally runs in a thread executor), after
the commit, and must be quick and thread-safe; an exception in one is logged and never reaches the
committing request.
"""

from __future__ import annotations

import contextlib
import logging
import weakref
from collections.abc import Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

logger = logging.getLogger(__name__)

#: The pseudo folder id of the notification-bus key a commit publishes. Real folder ids start
#: at 1, so no folder can collide with it.
ANY_FOLDER_FID = -1

Key = tuple[int, int]
CommitListener = Callable[[frozenset[int]], None]

_TOUCHED = "pyexchangeserver.changes.mailboxes"


def mailbox_changed_key(mailbox_id: int) -> Key:
    """The notification-bus key published when a transaction touching ``mailbox_id`` commits."""
    return (mailbox_id, ANY_FOLDER_FID)


def note_mailbox_change(session: Session, mailbox_id: int) -> None:
    """Remember that ``session``'s current transaction changed ``mailbox_id``.

    Filed under the innermost (savepoint) transaction, so rolling that savepoint back drops it.
    """
    transaction = session.get_nested_transaction() or session.get_transaction()
    session.info.setdefault(_TOUCHED, {}).setdefault(transaction, set()).add(mailbox_id)


class _Hooks:
    def __init__(self) -> None:
        self.listeners: list[CommitListener] = []


_HOOKS: weakref.WeakKeyDictionary[Any, _Hooks] = weakref.WeakKeyDictionary()


def _forget_under(session: Session, rolled_back: SessionTransaction) -> None:
    """Drop what was noted inside ``rolled_back`` or any transaction nested in it."""
    touched: dict[SessionTransaction | None, set[int]] | None = session.info.get(_TOUCHED)
    if not touched:
        return
    for transaction in list(touched):
        ancestor = transaction
        while ancestor is not None:
            if ancestor is rolled_back:
                del touched[transaction]
                break
            ancestor = ancestor.parent


def _install(factory: sessionmaker[Session]) -> _Hooks:
    hooks = _HOOKS.get(factory)
    if hooks is not None:
        return hooks
    hooks = _Hooks()
    _HOOKS[factory] = hooks

    def after_commit(session: Session) -> None:
        # A SAVEPOINT release also fires this event; only the outermost commit publishes (what
        # the released savepoints noted stays filed until then).
        if session.in_nested_transaction():
            return
        touched = session.info.pop(_TOUCHED, None)
        if not touched:
            return
        mailboxes = frozenset().union(*touched.values())
        for listener in tuple(hooks.listeners):
            try:
                listener(mailboxes)
            except Exception:  # noqa: BLE001 - the commit already happened; never fail the request
                logger.exception("commit listener %r failed", listener)

    def after_soft_rollback(session: Session, previous_transaction: SessionTransaction) -> None:
        if previous_transaction.nested:
            _forget_under(session, previous_transaction)

    def after_transaction_end(session: Session, transaction: SessionTransaction) -> None:
        # The outermost transaction is over. A commit has already published and emptied the
        # record; what is left belongs to a rollback or a session closed without committing.
        if transaction.parent is None:
            session.info.pop(_TOUCHED, None)

    event.listen(factory, "after_commit", after_commit)
    event.listen(factory, "after_soft_rollback", after_soft_rollback)
    event.listen(factory, "after_transaction_end", after_transaction_end)
    return hooks


def install_commit_hooks(factory: sessionmaker[Session]) -> None:
    """Install the commit/rollback hooks on ``factory`` (idempotent)."""
    _install(factory)


def add_commit_listener(
    factory: sessionmaker[Session], listener: CommitListener
) -> Callable[[], None]:
    """Call ``listener(mailbox_ids)`` after every commit through ``factory`` that changed mailboxes.

    Returns the function that removes the listener again.
    """
    hooks = _install(factory)
    hooks.listeners.append(listener)

    def remove() -> None:
        with contextlib.suppress(ValueError):
            hooks.listeners.remove(listener)

    return remove
