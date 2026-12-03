"""FindFolder ([MS-OXWSSRCH] §3.1.4.1) — enumerate the children of a folder.

Traversal picks the scope: Shallow returns a parent's direct children, Deep its whole subtree
ordered parents-before-children so a client building a tree always sees a folder after its parent.
SoftDeleted is the folders that were soft-deleted -- the dumpster; the store keeps none (a
HardDelete / SoftDelete removes the subtree outright), so it is an empty, successful view, as
Exchange answers a mailbox with nothing in its dumpster.

m:Restriction filters the folders ([MS-OXWSSRCH] 2.2.4.30; :mod:`..folder_restriction`): a client
that finds a folder by name, class or hidden flag gets only the folders that match. The result is
then paged by m:IndexedPageFolderView (an offset from the Beginning or the End) or
m:FractionalPageFolderView (a numerator over a denominator), both in :mod:`..paging`, which also
make the response say where the next page starts. TotalItemsInView is the count after the
restriction, before the page. A malformed view or restriction is the ResponseCodeType that names
it (ErrorInvalidPagingMaxRows, ErrorInvalidIndexedPagingParameters,
ErrorInvalidFractionalPagingParameters, ErrorInvalidValueForProperty, ErrorRestrictionTooLong,
ErrorInvalidArgument). Batch semantics apply per parent in m:ParentFolderIds (the singular
m:ParentFolderId wrapper is accepted too).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...store import Folder
from ..access import AccessContext, Right
from ..folder_restriction import FolderValues, RestrictionError, compile_restriction
from ..folders import folder_for_reference
from ..idcodes import folder_reference_error
from ..paging import PagingError, paginate, parse_page_view
from ..serializers import serialize_folder
from ..soap import first_child, operation_response, response_message
from .base import (
    EwsContext,
    base_shape,
    operation,
    requested_folder_extended_field_uris,
    requested_folder_fields,
    requested_parent_folder_elements,
)

#: FolderQueryTraversalType ([MS-OXWSSRCH] 2.2.5.3).
_TRAVERSALS = frozenset({"Shallow", "Deep", "SoftDeleted"})


def _children(session: Session, parent: Folder, *, deep: bool) -> list[Folder]:
    """The parent's direct children (Shallow) or subtree, parents first (Deep)."""
    result: list[Folder] = []
    frontier = [parent.fid]
    while frontier:
        layer = session.scalars(
            select(Folder)
            .where(Folder.mailbox_id == parent.mailbox_id, Folder.parent_fid.in_(frontier))
            .order_by(Folder.fid)
        ).all()
        result.extend(layer)
        if not deep:
            break
        frontier = [child.fid for child in layer]
    return result


def _readable(access: AccessContext, owner_id: int, children: list[Folder]) -> list[Folder]:
    """The children the caller's folder ACL lets them read in another mailbox (the same filter
    SyncFolderHierarchy applies to a delegate)."""
    return [child for child in children if access.resolve(owner_id, Right.READ, child) is not None]


@operation("FindFolder")
def handle_find_folder(ctx: EwsContext) -> str:
    def error(code: str) -> str:
        return operation_response("FindFolder", [response_message("FindFolder", "Error", code)])

    traversal = ctx.request.get("Traversal", "Shallow")
    if traversal not in _TRAVERSALS:
        return error("ErrorInvalidArgument")
    try:
        view = parse_page_view(ctx.request, "IndexedPageFolderView", "FractionalPageFolderView")
        restriction = first_child(ctx.request, "Restriction")
        matches = compile_restriction(restriction) if restriction is not None else None
    except (PagingError, RestrictionError) as exc:
        return error(exc.code)
    shape = base_shape(ctx.request)
    extra = requested_folder_fields(ctx.request)
    extended = requested_folder_extended_field_uris(ctx.request)
    messages: list[str] = []
    for reference in requested_parent_folder_elements(ctx.request):
        parent = folder_for_reference(
            ctx.session, ctx.mailbox, reference, access=ctx.access, right=Right.READ
        )
        if parent is None:
            messages.append(
                response_message("FindFolder", "Error", folder_reference_error(reference))
            )
            continue
        if traversal == "SoftDeleted":
            children: list[Folder] = []  # no dumpster: nothing has been soft-deleted
        else:
            children = _children(ctx.session, parent, deep=traversal == "Deep")
        if parent.mailbox_id != ctx.mailbox.id:
            # A folder shared from another mailbox: list only the descendants the caller's ACL
            # lets them read (SyncFolderHierarchy does the same).
            children = _readable(ctx.access, parent.mailbox_id, children)
        if matches is not None:
            try:
                children = [
                    child for child in children if matches(FolderValues(ctx.session, child))
                ]
            except RestrictionError as exc:  # a constant that does not fit the property
                messages.append(response_message("FindFolder", "Error", exc.code))
                continue
        page = paginate(len(children), view)
        folders = "".join(
            serialize_folder(ctx.session, child, shape, extra, extended)
            for child in children[page.start : page.stop]
        )
        inner = f"<m:RootFolder {page.attributes}><t:Folders>{folders}</t:Folders></m:RootFolder>"
        messages.append(response_message("FindFolder", "Success", "NoError", inner))
    return operation_response("FindFolder", messages)
