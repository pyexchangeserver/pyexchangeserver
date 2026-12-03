"""item: appointments are read, and PidTagMessageFlags is no stored property

Revision ID: a9c3e7f1b5d2
Revises: f7b2d9e4a6c1
Create Date: 2026-11-19 12:00:00.000000

Exchange never holds an unread calendar item, but the server created them unread, and macOS Mail
could not mark one read (a cancelled meeting in Deleted Items came back unread, in a retry loop):
it sets PidTagMessageFlags (0x0E07) through UpdateItem, which was stored as an opaque property and
never reached ``item.is_read``. The code now sets the read flag from mfRead, serves the property
computed, and creates appointments read; this data migration brings the existing rows in line:

* every ``IPM.Appointment`` / ``IPM.Appointment.*`` item (the class is case-insensitive) becomes
  read;
* every other item whose opaque 0x0E07 row holds a value with mfRead (bit 0x1) set becomes read
  too: the property was stored as an opaque value, and its read bit was never applied. The value
  is read as decimal or ``0x`` hex text, and only a well-formed one counts (its last digit is odd
  exactly when bit 0 is set, in either base), so a value that cannot be read is left alone;
* the opaque 0x0E07 rows a client stored are deleted -- they are ignored when serving now. The tag
  is compared as a number, not as a list of strings, so ``0xe07``, ``0x0E07``, ``0x00000E07`` and
  decimal ``3591`` (also with leading zeros) all go.

Each item made read gets a new change number from its mailbox's counter, as the store's
``allocate_change_numbers`` does for a live change (which leaves the folder's number alone, as
this does), so a client that synced the item unread picks the read flag up on its next sync
instead of keeping it unread until the item changes again. It is one numbering pass: a temporary
table lists the items to change, numbered ``0..n-1`` per mailbox in id order by a window function
(SQLite 3.25+; the image's Python carries 3.40+), and each statement after it is keyed on that
table, so the cost is linear in the items however many mailboxes or appointments there are. Plain
SQL, so offline ``--sql`` mode emits it too.

``downgrade`` leaves the data as it is: which appointments were unread, and what the opaque rows
held, is not recoverable, and the previous code works with read appointments.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a9c3e7f1b5d2"
down_revision: str | None = "f7b2d9e4a6c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TOUCH = "a9c3e7f1b5d2_touch"

#: An appointment (``IPM.Appointment`` and its subclasses), whatever the case of the class.
_APPOINTMENT = (
    "(lower(item.message_class) = 'ipm.appointment' "
    "OR lower(item.message_class) LIKE 'ipm.appointment.%')"
)

#: The tag part of a ``store_key`` row (``ews:xprop:|<set>|<set id>|<tag>|<name>|<id>``), lower-cased;
#: ``_IS_BARE_XPROP`` says the row names a bare tag (no property set, name or id).
_TAG = "lower(substr(p.prop_key, 13, length(p.prop_key) - 14))"
_IS_BARE_XPROP = f"p.prop_key LIKE 'ews:xprop:||%||' AND instr({_TAG}, '|') = 0"
#: PidTagMessageFlags 0x0E07, as hex (any zero padding) or decimal 3591 (any zero padding).
_IS_FLAGS_TAG = (
    f"(({_TAG} LIKE '0x%' AND ltrim(substr({_TAG}, 3), '0') = 'e07') "
    f"OR ltrim({_TAG}, '0') = '3591')"
)
#: The stored value is well-formed decimal or hex text whose last digit is odd (bit 0 set).
_VALUE = "lower(trim(p.value_text))"
_MF_READ_SET = (
    f"(({_VALUE} NOT GLOB '*[^0-9]*' AND {_VALUE} <> '' AND substr({_VALUE}, -1) IN "
    "('1','3','5','7','9')) "
    f"OR ({_VALUE} GLOB '0x[0-9a-f]*' AND {_VALUE} NOT GLOB '0x*[^0-9a-f]*' "
    "AND substr({v}, -1) IN ('1','3','5','7','9','b','d','f')))"
).replace("{v}", _VALUE)


def upgrade() -> None:
    op.execute(
        f"CREATE TEMPORARY TABLE {_TOUCH} ("
        "item_id INTEGER PRIMARY KEY, mailbox_id INTEGER NOT NULL, n INTEGER NOT NULL)"
    )
    op.execute(
        f"INSERT INTO {_TOUCH} (item_id, mailbox_id, n) "
        "SELECT item.id, item.mailbox_id, "
        "ROW_NUMBER() OVER (PARTITION BY item.mailbox_id ORDER BY item.id) - 1 "
        f"FROM item WHERE item.is_read = 0 AND ({_APPOINTMENT} OR EXISTS ("
        "SELECT 1 FROM item_property AS p WHERE p.item_id = item.id "
        f"AND {_IS_BARE_XPROP} AND {_IS_FLAGS_TAG} AND {_MF_READ_SET}))"
    )
    op.execute(f"CREATE INDEX {_TOUCH}_mailbox ON {_TOUCH} (mailbox_id)")
    # Number the items from their mailbox's counter, then move the counter past them.
    op.execute(
        "UPDATE item SET is_read = 1, change_number = "
        "(SELECT m.next_change_number FROM mailbox AS m WHERE m.id = item.mailbox_id) + "
        f"(SELECT t.n FROM {_TOUCH} AS t WHERE t.item_id = item.id) "
        f"WHERE item.id IN (SELECT item_id FROM {_TOUCH})"
    )
    op.execute(
        "UPDATE mailbox SET next_change_number = next_change_number + "
        f"(SELECT count(*) FROM {_TOUCH} AS t WHERE t.mailbox_id = mailbox.id) "
        f"WHERE id IN (SELECT mailbox_id FROM {_TOUCH})"
    )
    op.execute(f"DROP TABLE {_TOUCH}")
    op.execute(
        f"DELETE FROM item_property WHERE id IN (SELECT p.id FROM item_property AS p "
        f"WHERE {_IS_BARE_XPROP} AND {_IS_FLAGS_TAG})"
    )


def downgrade() -> None:
    """The data stays as the upgrade left it (see the module docstring)."""
