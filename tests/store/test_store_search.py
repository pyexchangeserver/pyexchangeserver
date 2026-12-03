"""Direct tests for :func:`store.search.search_items` — the structured predicate.

The EAS free-text path is exercised end-to-end by ``test_eas_search.py``; these
cover the item-2 ``predicate`` parameter in isolation: it is honored, scoped to
the named folder, mutually exclusive with ``free_text``, and byte-compatible
with the free-text path when it admits everything.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_item,
    create_user,
)
from pyexchangeserver.store.search import search_items
from pyexchangeserver.store.service import folder_by_role


def _make_mailbox(session: Session) -> Mailbox:
    user = create_user(session, "alice@example.com", "s3cret", display_name="Alice")
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _folder(session: Session, mailbox: Mailbox, role: SpecialFolder) -> Folder:
    folder = folder_by_role(session, mailbox.id, role)
    assert folder is not None
    return folder


def test_predicate_honored_and_folder_scoped(session: Session) -> None:
    mailbox = _make_mailbox(session)
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    drafts = _folder(session, mailbox, SpecialFolder.DRAFTS)
    alpha = create_item(session, folder=inbox, subject="alpha report")
    create_item(session, folder=inbox, subject="beta memo")
    create_item(session, folder=drafts, subject="alpha draft")  # matches, wrong folder

    def wants_alpha(item: Item) -> bool:
        return "alpha" in (item.subject or "").casefold()

    hits = search_items(
        session,
        mailbox,
        folder_fids=[inbox.fid],
        free_text=None,
        deep=False,
        predicate=wants_alpha,
    )
    assert [hit.item.mid for hit in hits] == [alpha.mid]


def test_predicate_and_free_text_together_raise() -> None:
    def always(item: Item) -> bool:
        return True

    with pytest.raises(ValueError, match="free_text or predicate"):
        search_items(
            Session(),  # never touched: the guard fires before any query
            Mailbox(),
            folder_fids=[1],
            free_text="term",
            deep=False,
            predicate=always,
        )


def test_admit_all_predicate_matches_free_text_none(session: Session) -> None:
    mailbox = _make_mailbox(session)
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    for subject in ("one", "two", "three"):
        create_item(session, folder=inbox, subject=subject)

    def admit_all(item: Item) -> bool:
        return True

    by_predicate = search_items(
        session, mailbox, folder_fids=[inbox.fid], free_text=None, deep=False, predicate=admit_all
    )
    by_free_text = search_items(
        session, mailbox, folder_fids=[inbox.fid], free_text=None, deep=False
    )
    assert [hit.item.mid for hit in by_predicate] == [hit.item.mid for hit in by_free_text]
    assert len(by_predicate) == 3


def test_a_contact_is_found_by_its_own_text_fields(session: Session) -> None:
    """MS-ASCNTC S03_TC01: Search for a contact by its FileAs. A contact has no subject, so its
    text properties are searched -- but not its photo or the private JSON rows."""
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)

    def contact(**fields: str) -> Item:
        return create_item(
            session,
            folder=contacts,
            message_class="IPM.Contact",
            subject="",
            properties=[
                ItemProperty(prop_key=f"eas:Contacts:{k}", prop_type=0x1F, value_text=v)
                for k, v in fields.items()
            ],
        )

    ann = contact(FileAs="Smith, Ann", Email1Address="ann@example.net")
    contact(FileAs="Jones, Bo", Picture="c21pdGgtcGhvdG8=", _children='["smith"]')

    def found(term: str) -> list[int]:
        hits = search_items(
            session, mailbox, folder_fids=[contacts.fid], free_text=term, deep=False
        )
        return [hit.item.mid for hit in hits]

    assert found("SMITH") == [ann.mid]
    assert found("ann@example") == [ann.mid]
    assert found("jones") != []  # the other contact, by its FileAs
    assert len(found("c21pdGgt")) == 0  # the photo bytes are not text
    assert found("zzz") == []
