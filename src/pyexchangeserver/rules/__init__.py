"""Server-side inbox rules: the delivery-time evaluation engine ([MS-OXORULE]).

The EWS operations (GetInboxRules/UpdateInboxRules, [MS-OXWSRULES] — under
``ews/operations/``) own the rule round-trip; :mod:`.engine` evaluates the
stored :class:`~pyexchangeserver.store.InboxRule` rows against each primary
Inbox delivery. Deliberately its own package, outside ``eas/`` and ``ews/``:
the engine is a store-side consumer invoked from
:func:`pyexchangeserver.delivery.deliver`'s hook seam.
"""

from __future__ import annotations

from .engine import compile_rule_predicate, maybe_apply_rules

__all__ = ["compile_rule_predicate", "maybe_apply_rules"]
