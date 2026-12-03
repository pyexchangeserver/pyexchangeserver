"""Shared operation infrastructure: context, registry, and store helpers.

Each handler is a synchronous function ``(EwsContext) -> str`` returning the
``m:<Name>Response`` XML fragment (the transport wraps it in the SOAP response
envelope), run inside the request's serialized store transaction. This mirrors
:mod:`pyexchangeserver.eas.commands.base`, with the operation name taken from
the first child of ``soap:Body`` instead of a query parameter.

An operation whose work is expensive and needs the database only briefly (CreateItem, for the
messages it sends or saves as MIME) also registers a :class:`Preparer`: the transport runs its two
steps BEFORE it opens the request's write transaction (a read-only look-up, then the work itself,
with no session at all) and hands the result to the handler as :attr:`EwsContext.prepared`.
A handler called without one does the same work inline,
in the caller's transaction.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any
from xml.etree.ElementTree import Element

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ...config import Config
from ...rspamd import LearnQueue
from ...slotsteps import Steps
from ...store import Mailbox, User
from ..access import AccessContext
from ..extended_property import ExtendedFieldURI, parse_field_uri
from ..itemshape import ItemShape, parse_item_shape
from ..serializers import FOLDER_FIELD_URIS
from ..soap import RequestHeader, first_child, local_name, response_message


@dataclass(slots=True)
class EwsContext:
    session: Session
    #: The authenticated principal (login); equal to ``access.principal``.
    user: User
    #: The EFFECTIVE mailbox the operation acts on (``access.effective_mailbox``).
    #: Equal to the principal's own mailbox until delegation retargets it via
    #: impersonation, so handlers reading ``ctx.mailbox`` become delegation-aware
    #: without change.
    mailbox: Mailbox
    #: The request's authorization context — the single place cross-mailbox
    #: access is decided (see :mod:`pyexchangeserver.ews.access`).
    access: AccessContext
    #: The operation element (first child of ``soap:Body``), namespaced tags.
    request: Element
    header: RequestHeader
    #: Server config, when the transport has one to hand (``None`` in tests
    #: and other config-less callers). Used to gate SRS-dependent behaviour
    #: (e.g. admitting RedirectToRecipients inbox-rule actions) on whether
    #: SRS is actually configured.
    config: Config | None = None
    #: Where a handler records the user's Junk / Not-Junk moves for rspamd to learn from after the
    #: request commits (:class:`~pyexchangeserver.rspamd.LearnQueue`). ``None`` -- rspamd not
    #: configured, or a caller with no transport (tests) -- means "do not even look".
    learn: LearnQueue | None = None
    #: What the operation's :class:`Preparer` made before the transaction opened (its compute
    #: step's result), or ``None``: the operation has no preparer, its read step found nothing to
    #: prepare, or the caller is no transport (a test calling the handler). The handler knows its
    #: own type.
    prepared: object | None = None
    #: The session factories the transport serves this request with: ``factory`` made ``session``
    #: and ``read_factory`` makes the read-only sessions a preparation reads through (``None``: the
    #: write factory's, the read then taking the write lock for a moment). Both are ``None`` for a
    #: caller that is no transport (a test calling a handler). A handler that must send in the
    #: middle of its work (UpdateItem's sending dispositions: the edit is stored first, then the
    #: message is composed with no transaction open) ends its transaction and reads through them;
    #: with none it does all of it in the caller's transaction.
    factory: sessionmaker[Session] | None = None
    read_factory: sessionmaker[Session] | None = None
    #: The client address and User-Agent of the request, as text for a notice mail (``""`` for a
    #: caller that is no transport).
    client: str = ""


@dataclass(frozen=True, slots=True)
class EwsReadContext:
    """What a :class:`Preparer`'s read step is given: the request and a session to READ through.

    ``session`` is a read-only one when the app has a read factory (the write factory's otherwise:
    the step reads either way and writes nothing). It is open only for the read step; its
    transaction ends before the compute step runs, so a read snapshot is never held through a long
    parse (it would stop every checkpoint, Litestream's included). ``user`` is authenticated on it
    and ``access`` is the request's access context on it, impersonation resolved (a denied one is
    the transport's fault answer, before any step runs). Nothing from ``session`` may outlive the
    step: the facts it returns are plain data.
    """

    session: Session
    user: User
    access: AccessContext
    request: Element
    header: RequestHeader
    config: Config | None = None

    @property
    def mailbox(self) -> Mailbox:
        """The mailbox the request acts on (:attr:`EwsContext.mailbox`)."""
        return self.access.effective_mailbox


#: A preparer's read step: the facts the work depends on, or ``None`` when there is nothing to
#: prepare (the request is answered by the handler alone, in the write transaction).
ReadStep = Callable[[EwsReadContext], "object | None"]
#: A preparer's compute step: the facts in, the prepared result out, with no session at all. The
#: ``ExitStack`` is the request's: whatever the step must hold until the write transaction has
#: ended (a large-message slot) is entered on it. ``Any`` for the facts: they are the read step's
#: own type, which only the operation's own code knows.
ComputeStep = Callable[[Any, ExitStack], object]
#: A preparer's optional load step, between the read and the compute: the facts in, the facts out,
#: with no session open when it is called. It takes what the compute step holds until the write
#: transaction has ended (a large-message slot, entered on the request's ``ExitStack``) BEFORE it
#: reads anything large, which it does through short read-only sessions of its own, made by the
#: factory it is given (a send waiting for its slot holds none of its
#: draft). ``Any`` for the facts, as for :data:`ComputeStep`.
LoadStep = Callable[[Any, sessionmaker[Session], ExitStack], Any]
#: A preparer's weigh: the facts in, the size in bytes of the message the operation will send or
#: compose, which its large-message slot is sized by. ``Any`` for the
#: facts, as above.
WeighStep = Callable[[Any], int]


@dataclass(frozen=True, slots=True)
class Preparer:
    """The steps an operation runs before its write transaction (see the module docstring): a read,
    an optional load and a compute.

    ``weigh`` is what the transport waits for the operation's large-message slot by, with nothing
    held, on the event loop (:func:`~pyexchangeserver.slotsteps.need_slot`), between the read step
    and the load step: the load and compute steps then find the request inside its slot, and the
    ask for one that they make (and a preparation inside the transaction makes again, which may not
    wait) passes under it. ``None``: the steps take their slot themselves and wait for it in the
    worker, which is only what a stand-in of a test does."""

    read: ReadStep
    compute: ComputeStep
    load: LoadStep | None = None
    weigh: WeighStep | None = None


OperationHandler = Callable[[EwsContext], str]
#: An operation's handler as steps (:data:`~pyexchangeserver.slotsteps.Steps`), for one whose work
#: may have to wait for a large-message slot in the middle of its transaction's handler, after
#: it has stored something (UpdateItem's sending dispositions store the edit, then send).
SteppedHandler = Callable[[EwsContext], Steps[str]]

REGISTRY: dict[str, OperationHandler] = {}

#: The operations that prepare their work before the write transaction (:class:`Preparer`), by name.
PREPARERS: dict[str, Preparer] = {}

#: The operations whose handler is also written as steps, by name (:data:`SteppedHandler`): the
#: transport runs these in place of the synchronous handler, which is the same work run to its end
#: in the calling thread (a handler a test calls).
STEPPED: dict[str, SteppedHandler] = {}


def operation(
    name: str, *, preparer: Preparer | None = None, steps: SteppedHandler | None = None
) -> Callable[[OperationHandler], OperationHandler]:
    """Register an operation's handler, its :class:`Preparer` when it has one and its handler as
    steps (``steps``) when it may wait for a large-message slot in the middle of its work."""

    def register(handler: OperationHandler) -> OperationHandler:
        REGISTRY[name] = handler
        if preparer is not None:
            PREPARERS[name] = preparer
        if steps is not None:
            STEPPED[name] = steps
        return handler

    return register


def base_shape(request: Element) -> str:
    """FolderShape/ItemShape BaseShape: IdOnly | Default | AllProperties (default Default)."""
    for node in request.iter():
        if local_name(node.tag) == "BaseShape" and node.text:
            return node.text.strip()
    return "Default"


def item_shape(request: Element) -> str:
    """The BaseShape of the request's ItemShape: IdOnly | Default | AllProperties.

    It is NOT widened. A client that lists properties in AdditionalProperties (macOS ExchangeSync,
    Apple Mail, exchangelib: ``IdOnly`` + the fields it wants) gets the ItemId and exactly those
    properties, and one that adds to ``Default`` gets the Default set plus them
    ([MS-OXWSCORE] §3.1.4.4) -- :func:`item_response_shape` carries both halves to the serializer.
    A t:FieldURI nested in m:SortOrder names a sort key, not a property to return, and is not part
    of the shape either.
    """
    return base_shape(request)


def item_response_shape(request: Element) -> ItemShape:
    """The request's ItemShape as the serializer applies it: BaseShape + AdditionalProperties.

    Shared by GetItem, FindItem and SyncFolderItems so all three answer the same properties for
    the same ItemShape. ``t:ExtendedFieldURI`` entries are read separately
    (:func:`requested_extended_field_uris`).
    """
    return parse_item_shape(first_child(request, "ItemShape"), base_shape(request))


def requested_extended_field_uris(request: Element) -> list[ExtendedFieldURI]:
    """The valid ExtendedFieldURIs named in ItemShape/AdditionalProperties.

    Shared by GetItem and FindItem so both honor the same AdditionalProperties
    ExtendedFieldURI reads (the 0x1090 flag bridge and plain xprops).
    """
    shape = first_child(request, "ItemShape")
    additional = first_child(shape, "AdditionalProperties") if shape is not None else None
    uris: list[ExtendedFieldURI] = []
    for child in additional if additional is not None else ():
        if local_name(child.tag) == "ExtendedFieldURI":
            uri = parse_field_uri(child)
            if uri is not None:
                uris.append(uri)
    return uris


def _folder_additional_properties(request: Element) -> list[Element]:
    """The children of FolderShape/AdditionalProperties, in order (empty when absent)."""
    shape = first_child(request, "FolderShape")
    additional = first_child(shape, "AdditionalProperties") if shape is not None else None
    return list(additional) if additional is not None else []


def requested_folder_fields(request: Element) -> frozenset[str]:
    """The BaseFolderType elements named by FolderShape/AdditionalProperties' ``t:FieldURI``s.

    Lets an IdOnly request pull specific properties (FOLD S04 requests folder:FolderClass +
    folder:EffectiveRights over an IdOnly base shape). Shared by GetFolder, FindFolder and
    SyncFolderHierarchy, so they honor the same AdditionalProperties.
    """
    return frozenset(
        element
        for child in _folder_additional_properties(request)
        if local_name(child.tag) == "FieldURI"
        and (element := FOLDER_FIELD_URIS.get(child.get("FieldURI", ""))) is not None
    )


def requested_folder_extended_field_uris(request: Element) -> list[ExtendedFieldURI]:
    """The valid ExtendedFieldURIs named in FolderShape/AdditionalProperties.

    The folder counterpart of :func:`requested_extended_field_uris`: what a client asks of every
    folder beyond the standard elements (macOS 27 Mail: PidTagEntryId and PidTagAttributeHidden).
    A URI with a conflicting attribute combination names nothing and is dropped, not an error.
    """
    uris: list[ExtendedFieldURI] = []
    for child in _folder_additional_properties(request):
        if local_name(child.tag) == "ExtendedFieldURI":
            uri = parse_field_uri(child)
            if uri is not None:
                uris.append(uri)
    return uris


def requested_item_ids(request: Element) -> list[str]:
    """m:ItemIds' ItemId children's ``Id`` attributes, in order."""
    item_ids = first_child(request, "ItemIds")
    if item_ids is None:
        return []
    return [child.get("Id", "") for child in item_ids if local_name(child.tag) == "ItemId"]


def requested_attachment_ids(request: Element) -> list[str]:
    """m:AttachmentIds' AttachmentId children's ``Id`` attributes, in order."""
    attachment_ids = first_child(request, "AttachmentIds")
    if attachment_ids is None:
        return []
    return [
        child.get("Id", "") for child in attachment_ids if local_name(child.tag) == "AttachmentId"
    ]


#: Most ids one GetItem, GetAttachment or GetFolder request is answered for, repeats counted.
#: macOS Mail asks for a folder's items about 416 at a time in its first sync, and never asks
#: again for an id answered ErrorBatchProcessingStopped: with a cap below its batch, the messages
#: past the cap never reach it. The answer's bytes stay bounded by :data:`MAX_ANSWER_BYTES`.
MAX_REQUESTED_IDS = 1000

#: Most bytes of answer those three and FindItem build before they stop serving more ids.
MAX_ANSWER_BYTES = 64 * 1024 * 1024


def answer_ids[T](
    name: str,
    ids: Sequence[T],
    answer: Callable[[T], str],
    stopped_xml: str,
    *,
    max_ids: int | None = None,
) -> list[str]:
    """The response messages of a batch operation ``name``: one per requested id, in request order.

    ``answer`` builds the message of one id. Only the first ``max_ids`` ids (default
    :data:`MAX_REQUESTED_IDS`) are answered, and none once the messages built so far come to
    :data:`MAX_ANSWER_BYTES` (the one that takes them past it is kept, so a single item is always
    served). Every id after that gets an Error message of its own, ``ErrorBatchProcessingStopped``
    ([MS-OXWSCDATA]: the web service stopped processing the remaining items of the request), so
    the client still matches answers to ids by position and knows which to ask for again.
    ``stopped_xml`` is the member the operation's schema takes even in an error answer
    (``<m:Items/>``, ``<m:Attachments/>``, ``<m:Folders/>``; none for FindItem).
    """
    limit = MAX_REQUESTED_IDS if max_ids is None else max_ids
    stopped = response_message(name, "Error", "ErrorBatchProcessingStopped", stopped_xml)
    messages: list[str] = []
    built = 0
    for position, entry in enumerate(ids):
        if position >= limit or built >= MAX_ANSWER_BYTES:
            messages.append(stopped)
            continue
        message = answer(entry)
        built += len(message) if message.isascii() else len(message.encode("utf-8"))
        messages.append(message)
    return messages


def requested_folder_elements(request: Element) -> list[Element]:
    """m:FolderIds' DistinguishedFolderId/FolderId children, in order.

    Each element is a folder reference for
    :func:`pyexchangeserver.ews.folders.folder_for_reference`.
    """
    folder_ids = first_child(request, "FolderIds")
    if folder_ids is None:
        return []
    return [
        child
        for child in folder_ids
        if local_name(child.tag) in ("DistinguishedFolderId", "FolderId")
    ]


def requested_parent_folder_elements(request: Element) -> list[Element]:
    """m:ParentFolderIds' folder references (a bare m:ParentFolderId is accepted too).

    The FindFolder/FindItem parent list; each element is a folder reference for
    :func:`pyexchangeserver.ews.folders.folder_for_reference`.
    """
    node = first_child(request, "ParentFolderIds")
    if node is None:
        node = first_child(request, "ParentFolderId")
    return list(node) if node is not None else []


def mailbox_for(session: Session, user: User) -> Mailbox:
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    if mailbox is None:  # pragma: no cover - a provisioned user always has a mailbox
        raise LookupError(f"user {user.primary_address} has no mailbox")
    return mailbox
