"""Direct tests for :func:`store.search.search_items` — the structured predicate — and for
:func:`store.search.find_people`, whom the web's recipient fields offer.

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
    add_alias,
    create_folder,
    create_item,
    create_user,
)
from pyexchangeserver.store.search import find_people, search_items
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


# --------------------------------------------------------------------------------------------
# Whom a few typed letters mean
# --------------------------------------------------------------------------------------------


def _contact(folder: Folder, session: Session, *addresses: str, subject: str = "", **names: str):
    fields = {**names, **{f"Email{n}Address": a for n, a in enumerate(addresses, 1)}}
    return create_item(
        session,
        folder=folder,
        message_class="IPM.Contact",
        subject=subject,
        properties=[
            ItemProperty(prop_key=f"eas:Contacts:{k}", prop_type=0x1F, value_text=v)
            for k, v in fields.items()
        ],
    )


def _offered(session: Session, mailbox: Mailbox, text: str) -> list[tuple[str, str]]:
    return [(person.name, person.address) for person in find_people(session, mailbox.id, text)]


@pytest.mark.parametrize(
    "typed",
    ["ben", "moor", "ben m", "ben moor", "moor ben", "Moor, Ben", "BEN  MOOR ", "moo be", "oor"]
    + ["ben@", "example.net", "ben example", "moor example.net"],
)
def test_a_contact_is_found_by_every_word_of_its_name(session: Session, typed: str) -> None:
    """Its first and last name stand in fields of their own, and its File As has a comma."""
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    ben = {"FirstName": "Ben", "LastName": "Moor", "FileAs": "Moor, Ben"}
    _contact(contacts, session, "ben@example.net", **ben)
    _contact(contacts, session, "ann@example.org", FirstName="Ann", LastName="Lee")
    assert _offered(session, mailbox, typed) == [("Ben Moor", "ben@example.net")]


@pytest.mark.parametrize("typed", ["ben lee", "ben ann@", "moor, ann", "", "  ", ",", "%", "_"])
def test_nobody_has_only_one_of_the_words(session: Session, typed: str) -> None:
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    _contact(contacts, session, "ben@example.net", FirstName="Ben", LastName="Moor")
    _contact(contacts, session, "ann@example.org", FirstName="Ann", LastName="Lee")
    assert _offered(session, mailbox, typed) == []


@pytest.mark.parametrize("typed", ["Él", "él", "élodie ø", "ØSTER", "øster", "élodie østergaard"])
def test_letters_with_accents_are_the_same_in_both_cases(session: Session, typed: str) -> None:
    """SQLite's LIKE and lower() know the letters of ASCII alone."""
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    _contact(contacts, session, "elo@example.net", FirstName="Élodie", LastName="Østergaard")
    assert _offered(session, mailbox, typed) == [("Élodie Østergaard", "elo@example.net")]


def test_who_is_called_so_comes_before_who_has_it_in_an_address(session: Session) -> None:
    """Thirty people at leeds.example hid Lee Chan, who was made last."""
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    for n in range(30):
        _contact(contacts, session, f"c{n}@leeds.example", FirstName="Colleague", LastName=f"No{n}")
    _contact(contacts, session, "lee@example.org", FirstName="Zoe", LastName="Quinn")
    _contact(contacts, session, "ann@example.net", FirstName="Ann", LastName="O'Lee-Leeson")
    _contact(contacts, session, "chan@example.net", FirstName="Lee", LastName="Chan")
    create_user(session, "leela@example.com", "s3cret", display_name="Leela Home")
    for typed in ("le", "lee"):
        offered = _offered(session, mailbox, typed)
        # a first name, a last name, an address that begins so, and then the rest
        assert offered[:4] == [
            ("Lee Chan", "chan@example.net"),
            ("Leela Home", "leela@example.com"),
            ("Ann O'Lee-Leeson", "ann@example.net"),
            ("Zoe Quinn", "lee@example.org"),
        ], typed
        assert {f"c{n}@leeds.example" for n in range(30)} <= {address for _, address in offered[4:]}


@pytest.mark.parametrize(
    ("fields", "name"),
    [
        ({"FirstName": "Ben", "LastName": "Moor", "FileAs": "Moor, Ben"}, "Ben Moor"),
        ({"FirstName": "Ben", "LastName": "Moor", "FileAs": "Acme (Moor, Ben)"}, "Ben Moor"),
        ({"FirstName": "Ben", "FileAs": "Ben (plumber)"}, "Ben (plumber)"),
        ({"LastName": "Moor"}, "Moor"),
        ({"FileAs": "The plumber"}, "The plumber"),
        ({"CompanyName": "Acme Ltd"}, "Acme Ltd"),
        ({"FirstName": "Ben", "CompanyName": "Acme Ltd"}, "Ben"),
        ({}, ""),
        # the family name comes first in these, and the blank is a choice
        ({"FirstName": "太郎", "LastName": "田中"}, "田中太郎"),
        ({"FirstName": "太郎", "LastName": "田中", "FileAs": "田中, 太郎"}, "田中 太郎"),
        ({"FirstName": "太郎", "LastName": "田中", "FileAs": "田中\uff0c太郎"}, "田中 太郎"),
        ({"FirstName": "太郎", "LastName": "田中", "FileAs": "田中 太郎"}, "田中 太郎"),
        ({"FirstName": "太郎", "LastName": "田中", "FileAs": "田中太郎"}, "田中太郎"),
        ({"FirstName": "太郎", "LastName": "田中", "FileAs": "Taro at work"}, "田中太郎"),
        ({"FirstName": "철수", "LastName": "김"}, "김철수"),
        ({"FirstName": "Taro", "LastName": "田中"}, "Taro 田中"),
        ({"FirstName": "Taro", "LastName": "Tanaka", "FileAs": "Tanaka, Taro"}, "Taro Tanaka"),
    ],
)
def test_the_name_a_contact_is_written_to_by(session: Session, fields: dict, name: str) -> None:
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    _contact(contacts, session, "someone@example.net", **fields)
    assert _offered(session, mailbox, "someone@") == [(name, "someone@example.net")]
    if name:
        assert _offered(session, mailbox, name) == [(name, "someone@example.net")]


@pytest.mark.parametrize("file_as", ["", "田中, 太郎", "田中 太郎", "田中太郎"])
@pytest.mark.parametrize("typed", ["田中太郎", "田中太", "田中", "太郎", "田中 太郎", "太郎 田中"])
def test_a_name_without_a_blank_is_found_as_people_write_it(
    session: Session, typed: str, file_as: str
) -> None:
    """An input method puts the whole name into the field at once."""
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    taro = {"FirstName": "太郎", "LastName": "田中", "FileAs": file_as}
    _contact(contacts, session, "taro@example.net", **taro)
    create_user(session, "hanako@example.com", "s3cret", display_name="佐藤 花子")
    ((_name, address),) = _offered(session, mailbox, typed)
    assert address == "taro@example.net"
    assert _offered(session, mailbox, "佐藤花") == [("佐藤 花子", "hanako@example.com")]


def test_what_else_somebody_was_found_by_is_told(session: Session) -> None:
    """The page keeps the line while one goes on typing that name. (Nothing else of them is told:
    another address of a colleague is not everybody's business.)"""
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    names = {"FirstName": "Elizabeth", "LastName": "Hall", "FileAs": "Lizzie"}
    _contact(contacts, session, "eh@example.net", **names)
    ben = create_user(session, "ben@example.com", "s3cret", display_name="Ben Moor")
    add_alias(session, ben, "workshop@example.com")
    add_alias(session, ben, "secret@example.com")
    (lizzie,) = find_people(session, mailbox.id, "liz")
    assert (lizzie.name, lizzie.also) == ("Elizabeth Hall", ("Lizzie",))
    (found,) = find_people(session, mailbox.id, "worksh")
    assert (found.address, found.also) == ("ben@example.com", ("workshop@example.com",))
    (found,) = find_people(session, mailbox.id, "ben m")
    assert (found.name, found.also) == ("Ben Moor", ())


def test_a_contact_with_nothing_but_a_subject_has_that_as_its_name(session: Session) -> None:
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    _contact(contacts, session, "d@example.net", subject="Dana Hill")
    assert _offered(session, mailbox, "dana") == [("Dana Hill", "d@example.net")]


def test_of_several_addresses_those_are_offered_that_are_meant(session: Session) -> None:
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    home, work = "jo@home.example", "Jo Reed <jo.reed@work.example>"
    _contact(contacts, session, home, work, "no address", FirstName="Jo", LastName="Reed")
    both = [("Jo Reed", "jo@home.example"), ("Jo Reed", "jo.reed@work.example")]
    assert _offered(session, mailbox, "jo") == both
    assert _offered(session, mailbox, "reed work") == both[1:]
    assert _offered(session, mailbox, "jo.reed@") == both[1:]


def test_an_address_is_offered_once_and_a_deleted_contact_not_at_all(session: Session) -> None:
    mailbox = _make_mailbox(session)
    contacts = _folder(session, mailbox, SpecialFolder.CONTACTS)
    deleted = _folder(session, mailbox, SpecialFolder.DELETED)
    below = create_folder(
        session, mailbox_id=mailbox.id, parent_fid=deleted.fid, display_name="Old people"
    )
    _contact(contacts, session, "Alice@Example.com", FirstName="My", LastName="Self")
    _contact(deleted, session, "alice@old.example", FirstName="Alice", LastName="Before")
    _contact(below, session, "alice@older.example", FirstName="Alice", LastName="Long Before")
    # the directory knows her as Alice
    assert _offered(session, mailbox, "alice") == [("Alice", "alice@example.com")]
    assert _offered(session, mailbox, "self") == [("My Self", "Alice@Example.com")]
