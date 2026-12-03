"""Store-level property-bag constants shared across protocol layers.

``PT_UNICODE`` and ``CATEGORIES_KEY`` moved here from
``eas/dataclasses/email.py`` so store-side code — the delivery-time rules
engine's categorize action (:func:`~pyexchangeserver.store.service.set_categories`)
— can stamp the category row without importing the EAS layer (``store/`` and
``delivery.py`` deliberately never import ``eas/``).
``eas/dataclasses/email.py`` re-imports both names from here, making this
module the single source of truth: an EAS-set and a rule-set category land on
the SAME :class:`~pyexchangeserver.store.models.ItemProperty` ``prop_key`` row.
"""

from __future__ import annotations

#: MAPI property type PtypString ([MS-OXCDATA] 2.11.1).
PT_UNICODE = 0x1F

#: Property-bag key for the email category list, stored as a JSON array in one
#: :class:`~pyexchangeserver.store.models.ItemProperty` row (the leading
#: underscore marks a non-wire container property).
CATEGORIES_KEY = "eas:Email:_categories"

#: Property-bag key for the follow-up flag (JSON object), keyed like the calendar
#: recurrence blob (the leading underscore marks a non-wire container property).
#: Re-exported from ``eas/dataclasses/email.py``, where it used to live.
FLAG_KEY = "eas:Email:_flag"

#: Message property the EWS surface keeps for "a client edited this item after it was
#: created" (mfUnmodified cleared; [MS-OXCMSG] 2.2.1.6). Re-exported from
#: ``ews/serializers.py``; the web notes model reads it as ``MODIFIED_KEY``.
MSG_MODIFIED = "ews:msg:Modified"
