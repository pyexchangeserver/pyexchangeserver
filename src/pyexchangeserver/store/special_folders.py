"""The special-folder registry.

Every mailbox is bootstrapped with a fixed set of well-known folders. Each
access protocol resolves the same roles to concrete folder IDs:

* EAS FolderSync ``Type`` codes ([MS-ASCMD] 2.2.3.186.3)
* EWS ``DistinguishedFolderIdNameType`` names ([MS-OXWSCDATA] 2.2.5.10)
* MAPI special-folder set ([MS-OXOSFLD])

A missing role silently breaks a client feature (e.g. no Notes folder → the iOS
"Notes" toggle does nothing, with no protocol error), and an EWS client that asks for a
well-known folder the server does not have can fail hard (macOS 27 Mail exits on launch when
``journal`` is missing). So the full set is created at mailbox creation, mapped here in one place,
in three groups ([MS-OXWSCDATA] 2.2.5.10 names 46 of them, 11 of which -- the archive*,
``voicemail`` and ``publicfoldersroot`` -- exist on real Exchange only with an optional feature on
and stay "not found"):

* :data:`DEFAULT_FOLDERS` -- the original eleven (ten for the IPM subtree, the Finder outside it).
  EAS sees the mail/PIM ones; nothing may ever change their object ids.
* :data:`PROVISIONED_FOLDERS` -- the rest of what a real mailbox always has (Journal, the Sync
  Issues family, the Recoverable Items tree): created with every new mailbox, and added to an
  existing one by the startup upgrade. EWS-only.
* :data:`ON_DEMAND_FOLDERS` -- placeholders for what real clients create themselves on first use
  (Conversation History, Recipient Cache, ...): created the first time the mailbox's OWNER
  resolves the name over EWS. EWS-only.

The tree is Exchange's: the mailbox root (``SpecialFolder.MAILBOX_ROOT``, EWS ``root``, no parent)
holds the IPM subtree root (``SpecialFolder.ROOT``, EWS ``msgfolderroot``) -- under which every
user-visible folder lives -- and the non-IPM system folders (the Finder). EAS sees the IPM
subtree only.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass


class SpecialFolder(enum.StrEnum):
    """Well-known folder roles. ``value`` is our stable internal role name."""

    #: The IPM subtree root -- EWS ``msgfolderroot``, "Top of Information Store". Every
    #: user-visible folder (the defaults, the Journal, user folders) hangs off it, EAS
    #: reports its children with ParentId "0", and it is never itself listed by EAS
    #: nor a member of the IPM subtree it roots. Its parent is :attr:`MAILBOX_ROOT`. (The
    #: role keeps its original name, ``"root"``, because it is stored in every database.)
    ROOT = "root"
    #: The non-IPM mailbox root -- EWS ``root``, MAPI's "Root Container": the parent of the
    #: IPM subtree (:attr:`ROOT`) and of the non-IPM system folders such as the Finder
    #: (:attr:`SEARCH_FOLDERS_ROOT`). The one folder with no parent, so it is a member of no
    #: synced hierarchy at all; invisible to EAS.
    MAILBOX_ROOT = "mailboxroot"
    INBOX = "inbox"
    DRAFTS = "drafts"
    SENT = "sent"
    DELETED = "deleted"
    OUTBOX = "outbox"
    JUNK = "junk"
    CALENDAR = "calendar"
    CONTACTS = "contacts"
    TASKS = "tasks"
    NOTES = "notes"
    #: The Search Folders root (the Exchange "Finder" folder). A non-IPM system
    #: folder -- a child of :attr:`MAILBOX_ROOT`, outside the IPM subtree -- that EWS
    #: resolves (DistinguishedFolderId "searchfolders") and syncs when asked for the
    #: mailbox root's hierarchy, but Exchange hides from ActiveSync -- kept out of EAS
    #: FolderSync (see :func:`pyexchangeserver.store.sync.sync_hierarchy`).
    SEARCH_FOLDERS_ROOT = "searchfolders"
    #: The Journal folder (``IPF.Journal``). Real Exchange puts one in every mailbox
    #: ([MS-OXOSFLD] 3.1.1.1, Top of Personal Folders) and EWS resolves it as
    #: ``DistinguishedFolderId`` "journal" -- macOS Mail 844 asks for it at account setup, in the
    #: same batch GetFolder as the standard mail folders. EWS-only (no EAS Type, nothing serves
    #: Journal items, EAS has no Journal sync class). It was created on demand until m3c; it is
    #: now one of the :data:`PROVISIONED_FOLDERS`, and a row an earlier build created on demand is
    #: that very folder (matched by role).
    JOURNAL = "journal"

    # --- m3c: the rest of the standard set. Every role's value is its EWS distinguished name. ---
    #: The Sync Issues folder ([MS-OXOSFLD] 3.1.1.1) and its three children.
    SYNC_ISSUES = "syncissues"
    CONFLICTS = "conflicts"
    LOCAL_FAILURES = "localfailures"
    SERVER_FAILURES = "serverfailures"
    #: The Recoverable Items tree ("the dumpster"): a hidden non-IPM folder under the mailbox
    #: root with four hidden children. Placeholders -- nothing is ever moved into them yet.
    RECOVERABLE_ITEMS = "recoverableitemsroot"
    RECOVERABLE_ITEMS_DELETIONS = "recoverableitemsdeletions"
    RECOVERABLE_ITEMS_VERSIONS = "recoverableitemsversions"
    RECOVERABLE_ITEMS_PURGES = "recoverableitemspurges"
    RECOVERABLE_ITEMS_DISCOVERY_HOLDS = "recoverableitemsdiscoveryholds"
    #: Folders real clients create themselves on first use; here created when the owner first
    #: asks for the name (:data:`ON_DEMAND_FOLDERS`).
    CONVERSATION_HISTORY = "conversationhistory"
    RECIPIENT_CACHE = "recipientcache"
    QUICK_CONTACTS = "quickcontacts"
    IM_CONTACT_LIST = "imcontactlist"
    TO_DO_SEARCH = "todosearch"
    FAVORITES = "favorites"
    MY_CONTACTS = "mycontacts"
    PEOPLE_CONNECT = "peopleconnect"
    ME_CONTACT = "mecontact"
    PERSON_METADATA = "personmetadata"
    DIRECTORY = "directory"
    ADMIN_AUDIT_LOGS = "adminauditlogs"


@dataclass(frozen=True, slots=True)
class FolderSpec:
    """Static descriptor for a standard folder (a default, a provisioned or an on-demand one)."""

    role: SpecialFolder
    display_name: str
    #: MAPI container class ([MS-OXOSFLD]); drives item-class defaults. Empty = none (the
    #: serializer omits ``t:FolderClass``, as Exchange does for a non-IPM container).
    folder_class: str
    #: EAS FolderSync Type code ([MS-ASCMD] 2.2.3.186.3); None = not surfaced to EAS.
    eas_type: int | None
    #: EWS DistinguishedFolderIdNameType ([MS-OXWSCDATA] 2.2.5.10).
    ews_name: str
    #: The role of the folder this one hangs off -- the one source of truth for where it lives.
    #: The IPM root (the default) puts it in the IPM subtree, as every user-visible folder is;
    #: :attr:`SpecialFolder.MAILBOX_ROOT` puts it outside it, among Exchange's non-IPM system
    #: folders (the Finder, Recoverable Items); another standard folder nests it (the Sync
    #: Issues children, Recoverable Items' children, the hidden contact folders under Contacts).
    #: A parent is always listed before its children within a tuple of specs.
    parent: SpecialFolder = SpecialFolder.ROOT
    #: PidTagAttributeHidden (0x10F4, [MS-OXPROPS] 2.611; [MS-OXCFOLD] 2.2.2.2.2.1: "nonzero if the
    #: folder is hidden"). Served over EWS as that folder extended property -- macOS 27 Mail
    #: asks for it on every folder -- and derived from the role, never stored: a user-created
    #: folder is never hidden, and UpdateFolder cannot set it. A hidden folder is still listed by
    #: an EWS hierarchy call; the flag is how a client tells it from a visible one.
    hidden: bool = False

    @property
    def non_ipm(self) -> bool:
        """True for a folder outside the IPM subtree: following :attr:`parent` upward reaches the
        mailbox root rather than the IPM root. (Derived, so it cannot disagree with the parent.)"""
        return not _within_ipm_subtree(self.parent)


def _within_ipm_subtree(role: SpecialFolder) -> bool:
    """Whether a folder with this role sits in the IPM subtree (under, or being, the IPM root)."""
    seen: set[SpecialFolder] = set()
    while role is not SpecialFolder.ROOT:
        if role is SpecialFolder.MAILBOX_ROOT or role in seen:
            return False
        seen.add(role)
        role = SPEC_BY_ROLE[role].parent
    return True


# EAS Type codes ([MS-ASCMD] 2.2.3.186.3): 1 generic, 2 Inbox, 3 Drafts,
# 4 Deleted, 5 Sent, 6 Outbox, 7 Tasks, 8 Calendar, 9 Contacts, 10 Notes,
# 12 user-created mail. NOTE: there is NO Junk type code — 19 is "Recipient
# information cache". Exchange reports Junk Email as Type 12; advertising 19 makes
# clients treat Junk as the RI cache (hidden, un-manageable) with no error.
DEFAULT_FOLDERS: tuple[FolderSpec, ...] = (
    FolderSpec(SpecialFolder.INBOX, "Inbox", "IPF.Note", 2, "inbox"),
    FolderSpec(SpecialFolder.DRAFTS, "Drafts", "IPF.Note", 3, "drafts"),
    FolderSpec(SpecialFolder.DELETED, "Deleted Items", "IPF.Note", 4, "deleteditems"),
    FolderSpec(SpecialFolder.SENT, "Sent Items", "IPF.Note", 5, "sentitems"),
    FolderSpec(SpecialFolder.OUTBOX, "Outbox", "IPF.Note", 6, "outbox"),
    FolderSpec(SpecialFolder.JUNK, "Junk Email", "IPF.Note", 12, "junkemail"),
    FolderSpec(SpecialFolder.CALENDAR, "Calendar", "IPF.Appointment", 8, "calendar"),
    FolderSpec(SpecialFolder.CONTACTS, "Contacts", "IPF.Contact", 9, "contacts"),
    FolderSpec(SpecialFolder.TASKS, "Tasks", "IPF.Task", 7, "tasks"),
    FolderSpec(SpecialFolder.NOTES, "Notes", "IPF.StickyNote", 10, "notes"),
    # The Search Folders root ("Finder"). Non-IPM, so it carries the generic
    # container class and NO EAS Type (``eas_type=None``): Exchange never surfaces
    # it to ActiveSync FolderSync, only to EWS (``ews_name="searchfolders"``). It
    # MUST stay the last entry — appending keeps every existing folder's fid stable
    # (the EAS suites pin fids/counts). It hangs off the mailbox root, NOT the IPM root, so it is
    # outside the IPM subtree that EAS and an unscoped EWS SyncFolderHierarchy see.
    FolderSpec(
        SpecialFolder.SEARCH_FOLDERS_ROOT,
        "Finder",
        "IPF",
        None,
        "searchfolders",
        parent=SpecialFolder.MAILBOX_ROOT,
    ),
)
"""The original default folders: the IPM-subtree ones under ROOT, and the Finder under
MAILBOX_ROOT. The first object ids and change numbers of every mailbox, in this order; never
reorder, never insert (EAS folder ids and the transcripts that pin them depend on it)."""

#: The two root rows every mailbox has, top of the tree: MAILBOX_ROOT (no parent) > ROOT (the IPM
#: subtree) > everything user-visible. Neither is ever listed by EAS.
ROOT_ROLES: frozenset[SpecialFolder] = frozenset({SpecialFolder.MAILBOX_ROOT, SpecialFolder.ROOT})

#: What the IPM root row is called: real Exchange's ``msgfolderroot`` ([MS-OXWSCDATA] 2.2.5.10) is
#: "Top of Information Store" ([MS-OXOSFLD] "Top of Personal Folders"; Graph's mailFolder
#: documentation), and it carries NO container class -- ``IPF.Note`` it is not. The empty class
#: makes the EWS serializer omit ``t:FolderClass`` for the row, as Exchange does.
IPM_ROOT_DISPLAY_NAME = "Top of Information Store"
#: The container class of both root rows: none.
ROOT_FOLDER_CLASS = ""
#: What the mailbox root row is called. Real Exchange's ``root`` is MAPI's "Root Container" (MFCMAPI
#: shows that; [MS-OXCSTOR] 2.2.1.1.3 calls it the Root) but what EWS returns for its DisplayName
#: is UNSURE (no real capture) -- it may be empty. A
#: non-empty name is chosen on purpose, so nothing that keys on a DisplayName (logs, a name
#: lookup, tests) ever meets an empty string; no client matches on this text, it addresses
#: the root by its distinguished name or id. "Root Container" is the one name a Microsoft tool
#: is known to show.
MAILBOX_ROOT_DISPLAY_NAME = "Root Container"

#: The rest of what a real mailbox always has, all EWS-only (``eas_type=None``): created with
#: every new mailbox -- AFTER the roots and :data:`DEFAULT_FOLDERS`, so those keep the object ids
#: and change numbers EAS transcripts pin -- and added to an existing mailbox by the startup
#: upgrade (:func:`pyexchangeserver.store.provisioning.upgrade_mailboxes`), each with a fresh id
#: and change number so an EWS client's next SyncFolderHierarchy sees one Create per folder.
#: A parent precedes its children.
#:
#: * The Journal: macOS 27 Mail 844 hard-fails without it.
#: * Sync Issues and its three children: visible ``IPF.Note`` folders ([MS-OXOSFLD] 3.1.1.1).
#: * The Recoverable Items tree: hidden, non-IPM, no container class, under the mailbox root --
#:   the home of soft-deleted items. Placeholders that hold nothing today: DeleteItem SoftDelete
#:   still deletes outright (the store keeps no dumpster); they exist so the names resolve.
PROVISIONED_FOLDERS: tuple[FolderSpec, ...] = (
    FolderSpec(SpecialFolder.JOURNAL, "Journal", "IPF.Journal", None, "journal"),
    FolderSpec(SpecialFolder.SYNC_ISSUES, "Sync Issues", "IPF.Note", None, "syncissues"),
    FolderSpec(
        SpecialFolder.CONFLICTS,
        "Conflicts",
        "IPF.Note",
        None,
        "conflicts",
        parent=SpecialFolder.SYNC_ISSUES,
    ),
    FolderSpec(
        SpecialFolder.LOCAL_FAILURES,
        "Local Failures",
        "IPF.Note",
        None,
        "localfailures",
        parent=SpecialFolder.SYNC_ISSUES,
    ),
    FolderSpec(
        SpecialFolder.SERVER_FAILURES,
        "Server Failures",
        "IPF.Note",
        None,
        "serverfailures",
        parent=SpecialFolder.SYNC_ISSUES,
    ),
    FolderSpec(
        SpecialFolder.RECOVERABLE_ITEMS,
        "Recoverable Items",
        "",
        None,
        "recoverableitemsroot",
        parent=SpecialFolder.MAILBOX_ROOT,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.RECOVERABLE_ITEMS_DELETIONS,
        "Deletions",
        "",
        None,
        "recoverableitemsdeletions",
        parent=SpecialFolder.RECOVERABLE_ITEMS,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.RECOVERABLE_ITEMS_VERSIONS,
        "Versions",
        "",
        None,
        "recoverableitemsversions",
        parent=SpecialFolder.RECOVERABLE_ITEMS,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.RECOVERABLE_ITEMS_PURGES,
        "Purges",
        "",
        None,
        "recoverableitemspurges",
        parent=SpecialFolder.RECOVERABLE_ITEMS,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.RECOVERABLE_ITEMS_DISCOVERY_HOLDS,
        "DiscoveryHolds",
        "",
        None,
        "recoverableitemsdiscoveryholds",
        parent=SpecialFolder.RECOVERABLE_ITEMS,
        hidden=True,
    ),
)

#: Folders real clients create for themselves on first use, which this server creates the first
#: time their OWNER resolves the name over EWS (``ensure_standard_folder`` in the store's service
#: module; ``folder_for_distinguished_name(create_on_demand=True)``) -- never at provisioning,
#: never by another mailbox's delegate or stranger. A client that asks for the name finds a
#: folder; one that never asks never sees it. All EWS-only; a new one takes a fresh object id and
#: change number, so an EWS client's next SyncFolderHierarchy sees one Create.
#:
#: EVERY ONE IS A PLACEHOLDER THAT HOLDS NOTHING: no feature behind it exists here, and the server
#: never puts an item in it. Most are hidden (``PidTagAttributeHidden``), so a client that asks can
#: tell them from a visible folder; the ones under Contacts and the IPM root appear in an IPM
#: hierarchy sync only once they exist, which is why they are on demand and not provisioned.
#: Research 27 documents Recipient Cache, Quick Contacts, IM Contact List and Conversation
#: History; for the others (To-Do Search, Favorites, MyContacts, PeopleConnect, MeContact,
#: PersonMetadata, Directory, AdminAuditLogs) it is UNSURE of the parent / class / hidden flag, and
#: the value here is the owner-approved decision, not a measurement.
ON_DEMAND_FOLDERS: tuple[FolderSpec, ...] = (
    FolderSpec(
        SpecialFolder.CONVERSATION_HISTORY,
        "Conversation History",
        "IPF.Note",
        None,
        "conversationhistory",
    ),
    FolderSpec(
        SpecialFolder.RECIPIENT_CACHE,
        "Recipient Cache",
        "IPF.Contact.RecipientCache",
        None,
        "recipientcache",
        parent=SpecialFolder.CONTACTS,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.QUICK_CONTACTS,
        "Quick Contacts",
        "IPF.Contact.MOC.QuickContacts",
        None,
        "quickcontacts",
        parent=SpecialFolder.CONTACTS,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.IM_CONTACT_LIST,
        "IM Contact List",
        "IPF.Contact.MOC.ImContactList",
        None,
        "imcontactlist",
        parent=SpecialFolder.CONTACTS,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.TO_DO_SEARCH,
        "To-Do Search",
        "IPF.Task",
        None,
        "todosearch",
        parent=SpecialFolder.SEARCH_FOLDERS_ROOT,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.FAVORITES,
        "Favorites",
        "IPF.Note",
        None,
        "favorites",
        parent=SpecialFolder.MAILBOX_ROOT,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.MY_CONTACTS,
        "MyContacts",
        "IPF.Note",
        None,
        "mycontacts",
        parent=SpecialFolder.MAILBOX_ROOT,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.PEOPLE_CONNECT,
        "PeopleConnect",
        "",
        None,
        "peopleconnect",
        parent=SpecialFolder.MAILBOX_ROOT,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.ME_CONTACT,
        "MeContact",
        "IPF.Contact",
        None,
        "mecontact",
        parent=SpecialFolder.MAILBOX_ROOT,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.PERSON_METADATA,
        "PersonMetadata",
        "IPF.Contact",
        None,
        "personmetadata",
        parent=SpecialFolder.MAILBOX_ROOT,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.DIRECTORY,
        "Directory",
        "",
        None,
        "directory",
        parent=SpecialFolder.MAILBOX_ROOT,
        hidden=True,
    ),
    FolderSpec(
        SpecialFolder.ADMIN_AUDIT_LOGS,
        "AdminAuditLogs",
        "",
        None,
        "adminauditlogs",
        parent=SpecialFolder.MAILBOX_ROOT,
        hidden=True,
    ),
)

#: Every standard folder spec, parents before children within each group.
STANDARD_FOLDERS: tuple[FolderSpec, ...] = (
    *DEFAULT_FOLDERS,
    *PROVISIONED_FOLDERS,
    *ON_DEMAND_FOLDERS,
)

#: The spec of each standard role.
SPEC_BY_ROLE: dict[SpecialFolder, FolderSpec] = {spec.role: spec for spec in STANDARD_FOLDERS}

#: The roles of the folders this server can create after the mailbox exists -- the provisioned
#: ones (for a mailbox that predates them) and the on-demand ones -- never a default folder.
CREATABLE_ROLES: frozenset[SpecialFolder] = frozenset(
    spec.role for spec in (*PROVISIONED_FOLDERS, *ON_DEMAND_FOLDERS)
)

#: The roles ActiveSync never lists (no EAS ``Type``): EWS clients see them, EAS clients do not.
#: :func:`pyexchangeserver.store.sync.sync_hierarchy` keeps them out of its default (EAS) view.
EWS_ONLY_ROLES: frozenset[SpecialFolder] = frozenset(
    spec.role for spec in STANDARD_FOLDERS if spec.eas_type is None
)

#: The default folders that live outside the IPM subtree, under the mailbox root (the Finder):
#: what the m3b upgrade moves under the mailbox root of a mailbox that predates it.
NON_IPM_ROLES: frozenset[SpecialFolder] = frozenset(
    spec.role for spec in DEFAULT_FOLDERS if spec.non_ipm
)

#: The special roles whose folder is hidden (:attr:`FolderSpec.hidden`): PidTagAttributeHidden
#: true. The mailbox root is one too ([MS-OXOSFLD]/research 27 row 13: "Y"); the IPM root and
#: the mail/PIM folders are not.
HIDDEN_ROLES: frozenset[str] = frozenset(
    {
        SpecialFolder.MAILBOX_ROOT.value,
        *(spec.role.value for spec in STANDARD_FOLDERS if spec.hidden),
    }
)


def is_hidden_folder(special_role: str | None) -> bool:
    """PidTagAttributeHidden of a folder: True iff its special role is a hidden one. A user-created
    folder (no role) and the store root are never hidden."""
    return special_role is not None and special_role in HIDDEN_ROLES


#: EAS FolderSync Type for each special role.
EAS_TYPE_BY_ROLE: dict[str, int] = {
    spec.role.value: spec.eas_type for spec in STANDARD_FOLDERS if spec.eas_type is not None
}

#: EAS FolderSync Type for a user-created folder, by its container class
#: ([MS-ASCMD] 2.2.3.186.3: 12 mail, 13 calendar, 14 contacts, 15 tasks, 17 notes).
_USER_FOLDER_TYPE_BY_CLASS: dict[str, int] = {
    "IPF.Note": 12,
    "IPF.Appointment": 13,
    "IPF.Contact": 14,
    "IPF.Task": 15,
    "IPF.Journal": 16,
    "IPF.StickyNote": 17,
}


def eas_folder_type(special_role: str | None, folder_class: str) -> int:
    """The EAS FolderSync Type code for a folder."""
    if special_role and special_role in EAS_TYPE_BY_ROLE:
        return EAS_TYPE_BY_ROLE[special_role]
    return _USER_FOLDER_TYPE_BY_CLASS.get(folder_class, 12)
