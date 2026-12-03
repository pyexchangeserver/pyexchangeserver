"""The shared message-action helpers that need no database."""

from __future__ import annotations

from typing import Any, cast

import pytest

from pyexchangeserver import itemactions


@pytest.mark.parametrize("stored", [None, "", "[1]", "1", "null", '"x"', "{not json"])
def test_flag_bag_reads_anything_but_an_object_as_no_flag(stored: str | None) -> None:
    assert itemactions.flag_bag(stored) is None
    assert itemactions.kept_flag_type(stored) == "Flag for follow up"


def test_flag_bag_reads_an_object() -> None:
    assert itemactions.flag_bag('{"Status": "2"}') == {"Status": "2"}
    assert itemactions.flag_bag("{}") == {}


def test_kept_flag_type_is_text_and_flagged_bag_keeps_it() -> None:
    stored = '{"Status": "1", "FlagType": 5}'
    assert itemactions.kept_flag_type(stored) == "5"
    assert itemactions.flagged_bag(stored, "S", "D") == {
        "Status": "2",
        "FlagType": "5",
        "StartDate": "S",
        "DueDate": "D",
    }
    assert itemactions.flagged_bag(None) == {"Status": "2", "FlagType": "Flag for follow up"}


# --- mark_folder_read -------------------------------------------------------------------------


def _statement(by_id: bool, mail_only: bool = False):  # type: ignore[no-untyped-def]
    """The SELECT mark_folder_read issues, captured through a recording session."""
    from types import SimpleNamespace

    seen: list[object] = []

    class _Recorder:
        def scalars(self, query):  # type: ignore[no-untyped-def]
            seen.append(query)
            return SimpleNamespace(all=lambda: [])

    itemactions.mark_folder_read(
        cast("Any", _Recorder()),
        cast("Any", SimpleNamespace(id=7)),
        mail_only=mail_only,
        by_id=by_id,
    )
    return str(cast("Any", seen[0]).compile(compile_kwargs={"literal_binds": True}))


def test_mark_folder_read_orders_by_id_only_when_asked() -> None:
    assert "ORDER BY item.id" in _statement(by_id=True)
    assert "ORDER BY" not in _statement(by_id=False)
    assert "LIKE" not in _statement(by_id=False)  # no mail-class clause for EWS
    assert "IPM.Note" in _statement(by_id=False, mail_only=True)


def test_mark_folder_read_mail_only_false_marks_a_non_mail_item(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    from pyexchangeserver.store import (
        Folder,
        Mailbox,
        SpecialFolder,
        create_db_engine,
        create_session_factory,
        create_user,
        init_schema,
        session_scope,
    )

    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ia.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "a@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        from pyexchangeserver.store import create_item

        mail = create_item(session, folder=inbox, subject="m", message_class="IPM.Note")
        contact = create_item(session, folder=inbox, subject="c", message_class="IPM.Contact")
        session.flush()
        assert not mail.is_read and not contact.is_read
        only_mail = itemactions.mark_folder_read(session, inbox, mail_only=True, by_id=True)
        assert (only_mail, mail.is_read, contact.is_read) == (1, True, False)
        everything = itemactions.mark_folder_read(session, inbox, mail_only=False, by_id=False)
        assert (everything, contact.is_read) == (1, True)


# --- empty_folder / purge_items argument rules -------------------------------------


def test_a_batched_empty_must_be_hard_and_ordered_by_id() -> None:
    from types import SimpleNamespace

    folder = cast("Any", SimpleNamespace(id=1, fid=1, mailbox_id=1))
    session = cast("Any", object())
    kwargs: dict[str, Any] = {"subfolders": True, "below": "refuse", "limit": 5}
    with pytest.raises(ValueError):
        itemactions.empty_folder(session, folder, disposal="move", by_id=True, **kwargs)
    with pytest.raises(ValueError):
        itemactions.empty_folder(session, folder, disposal="hard", by_id=False, **kwargs)
    with pytest.raises(ValueError):  # tombstoning subfolder messages is a batched matter
        itemactions.empty_folder(
            session,
            folder,
            disposal="hard",
            subfolders=True,
            below="skip",
            by_id=False,
            subfolder_items="tombstone",
        )


def test_purge_items_with_nothing_to_do_touches_nothing() -> None:
    session = cast("Any", object())  # any use of it would raise
    assert itemactions.purge_items(session, [], 5, subfolder_items="tombstone") == 0
    folder = cast("Any", object())
    assert itemactions.purge_items(session, [folder], 0, subfolder_items="cascade") == 0
