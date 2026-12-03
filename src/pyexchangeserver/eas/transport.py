"""The EAS HTTP endpoint (``/Microsoft-Server-ActiveSync``).

Handles the OPTIONS capability handshake and POST command dispatch: Basic auth
(cached), query parsing (plain or base64), WBXML decode/encode, and device
partnership upkeep. Ordinary commands run off the event loop via a thread
executor; Ping takes a dedicated async long-poll path.
"""

from __future__ import annotations

from contextlib import ExitStack

from aiohttp import web
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..accesslog import (
    RequestBody,
    access_record,
    install_access_log,
    keep_request_body,
    read_request_body,
)
from ..config import DEFAULT_HTTP_MAX_BODY_BYTES
from ..content.headerguard import DEFAULT_LIMITS, HeaderLimits
from ..httpguard import HttpAuthGuard, huge_request_turn
from ..rspamd import LearnQueue, RspamdClient
from ..slotsteps import Steps, need_slot, run_blocking, run_in_workers, start
from ..store import Device, User, add_commit_listener, mailbox_changed_key, session_scope
from .auth import (
    AuthCache,
    AuthError,
    SigninBusyError,
    authenticate,
    check_credentials,
    parse_basic_auth,
    run_signin,
)
from .commands import PREPARERS, REGISTRY, EasContext, Preparer, ReadContext
from .notify import BUS_KEY, NotificationBus
from .ping import PING_RETRY_AFTER_SECONDS, PINGS_KEY, PingRegistry, TooManyPingsError, run_ping
from .protocol import SERVER_VERSION, SUPPORTED_VERSIONS
from .query import EasQuery, EasQueryError, parse_query
from .wbxml import Element, WbxmlError, decode, encode

EAS_PATH = "/Microsoft-Server-ActiveSync"
WBXML_CONTENT_TYPE = "application/vnd.ms-sync.wbxml"
POLICY_KEY_HEADER = "X-MS-PolicyKey"

#: Namespace of each command's root element, for the protocol-error shape of
#: the common status codes ([MS-ASCMD] 2.2.4): a root-level Status in the
#: command's own namespace. Ping's error path lives in ping.py.
_STATUS_NS_BY_COMMAND: dict[str, str] = {
    "Sync": "AirSync",
    "FolderSync": "FolderHierarchy",
    "FolderCreate": "FolderHierarchy",
    "FolderDelete": "FolderHierarchy",
    "FolderUpdate": "FolderHierarchy",
    "GetItemEstimate": "GetItemEstimate",
    "ItemOperations": "ItemOperations",
    "MeetingResponse": "MeetingResponse",
    "MoveItems": "Move",
    "Provision": "Provision",
    "ResolveRecipients": "ResolveRecipients",
    "Search": "Search",
    "Find": "Find",
    "Settings": "Settings",
    "SendMail": "ComposeMail",
    "SmartReply": "ComposeMail",
    "SmartForward": "ComposeMail",
}


class CommandNotImplementedError(Exception):
    """A recognized command this server does not implement yet (HTTP 501)."""


def stale_policy_key(device: Device | None, query: EasQuery, header: str | None) -> bool:
    """True when the request presents a policy key the server did not issue.

    Deliberately narrow, preserving the never-demand-provisioning stance
    (eas/commands/provision.py): an absent or zero key is always accepted, so
    clients that never provision are unaffected. But a concrete key — the
    X-MS-PolicyKey header (plain queries) or the base64 query's policy-key
    field — that is not the one issued to this device draws the common Status
    144 ([MS-ASCMD] 2.2.4), telling the client to re-provision. The Provision
    command itself is exempted by the caller: recovery from a stale key
    happens through re-provisioning ([MS-ASPROV] 3.1.5.1). A device not seen yet (``None``) has been
    issued no key at all.
    """
    presented = header.strip() if header is not None else None
    if presented is None and query.policy_key is not None:
        presented = str(query.policy_key)
    if presented in (None, "", "0"):
        return False
    return presented != (device.policy_key if device is not None else None)


def _policy_error(command: str) -> Element:
    ns = _STATUS_NS_BY_COMMAND[command]
    response = Element(ns, command)
    response.add(Element(ns, "Status", text="144"))
    return response


def _device_field_error(query: EasQuery) -> Element | None:
    """Common Status 108/109 for an oversized device identity in the query.

    [MS-ASHTTP] 2.2.1.1.1.1 caps DeviceId and DeviceType at 32 characters; a
    longer value draws the common status for an invalid device ID (108) or
    device type (109) as a root-level Status in the command's own namespace
    (MSASCMD_S21_TC11/TC10 send 35-character values in plain-text queries).
    Absent values stay accepted — only the oversized shape is rejected.
    """
    if len(query.device_id) > 32:
        status = "108"
    elif len(query.device_type) > 32:
        status = "109"
    else:
        return None
    ns = _STATUS_NS_BY_COMMAND.get(query.command)
    if ns is None:
        return None
    response = Element(ns, query.command)
    response.add(Element(ns, "Status", text=status))
    return response


def _still_connected(request: web.Request) -> bool:
    """Whether the client that sent ``request`` is still on its connection (a held Ping asks)."""
    transport = request.transport
    return transport is not None and not transport.is_closing()


def _options_headers() -> dict[str, str]:
    commands = sorted(set(REGISTRY) | {"Ping"})
    return {
        "MS-Server-ActiveSync": SERVER_VERSION,
        "MS-ASProtocolVersions": ",".join(SUPPORTED_VERSIONS),
        "MS-ASProtocolCommands": ",".join(commands),
        "Public": "OPTIONS,POST",
        "Allow": "OPTIONS,POST",
    }


def find_device(session: Session, user: User, query: EasQuery) -> Device | None:
    """The device row ``query`` names for ``user``, or ``None`` when the device is not known yet."""
    return session.scalar(
        select(Device).where(Device.user_id == user.id, Device.device_id == query.device_id)
    )


def get_or_create_device(session: Session, user: User, query: EasQuery) -> Device:
    device = find_device(session, user, query)
    if device is None:
        device = Device(
            user_id=user.id,
            device_id=query.device_id or "unknown",
            device_type=query.device_type or "",
            protocol_version=query.protocol_version or "",
        )
        session.add(device)
        session.flush()
        return device
    if query.protocol_version:
        device.protocol_version = query.protocol_version
    if query.device_type:
        device.device_type = query.device_type
    return device


def _prepare(
    preparer: Preparer,
    reader: sessionmaker[Session],
    cache: AuthCache,
    query: EasQuery,
    auth_header: str | None,
    request_tree: Element | None,
    header_limits: HeaderLimits,
    policy_key_header: str | None,
    held: ExitStack,
) -> Steps[object | None]:
    """The first two phases of a command that prepares its work (:class:`Preparer`): what the
    handler is given as :attr:`EasContext.prepared`, or ``None`` when there is nothing to prepare.

    A read-only session (``reader``) authenticates the caller (an :class:`AuthError` is still a
    401), finds the device's row (never makes it: that is a write, and the write transaction does
    it), and gives the read step the request. The session is closed before anything is computed:
    the work takes as long as the message is large, and a read snapshot held through it would stop
    every checkpoint. The compute step then has no session at all, and holds on ``held`` whatever
    must stay held until the write transaction is over.

    Between the two a large message waits for its slot (``yield from need_slot``, sized by the
    preparer's ``weigh``): these are steps, so that whoever runs them waits on the event loop, with
    the worker free and nothing open. A command with a load step (Sync,
    for the drafts it prepares) has it run next, with no session open, and only then reads what is
    large, in short read-only sessions of its own made by ``reader``.

    A request the write phase will answer with the policy-key Status (144) is not prepared: the
    phone sends the message again after it has provisioned, and preparing it twice would be seconds
    of work, and a wait for a large-send slot, for nothing.
    """
    with reader() as session:
        user = authenticate(session, parse_basic_auth(auth_header), cache)
        device = find_device(session, user, query)
        if query.command != "Provision" and stale_policy_key(device, query, policy_key_header):
            return None
        facts = preparer.read(
            ReadContext(session, user, device, query, request_tree, header_limits)
        )
    if facts is None:
        return None
    if preparer.weigh is not None:
        yield from need_slot(preparer.weigh(facts))
    if preparer.load is not None:
        # (the load step reads what is large through short read-only sessions of its own: the one
        # above is closed)
        facts = preparer.load(facts, reader, held)
    return preparer.compute(facts, held)


def _process_command(
    factory: sessionmaker[Session],
    cache: AuthCache,
    query: EasQuery,
    auth_header: str | None,
    policy_key_header: str | None,
    body: bytes | RequestBody,
    learn: LearnQueue | None = None,
    header_limits: HeaderLimits = DEFAULT_LIMITS,
    read_factory: sessionmaker[Session] | None = None,
    *,
    suspend: bool = False,
) -> tuple[bytes, bool]:
    """Processing for an ordinary command, in the calling thread (a worker of the default
    executor, for the transport).

    Returns the encoded response and whether the client must reinitialize its synchronization
    state (:attr:`EasContext.reinitialize`, which decides the X-MS-RP headers).

    ``suspend`` is how a send waits for its large-message slot. False:
    the command runs to its end in this thread, which waits for the slot itself if it needs one (a
    caller with no event loop, a test). True, the transport's way: if the command needs a slot this
    raises :class:`~pyexchangeserver.slotsteps.SlotWaitError` as soon as it has read what it needs
    to know the size (the worker is free, nothing is open), and the transport waits on the event
    loop and has the rest run in a worker, inside the slot
    (:func:`~pyexchangeserver.slotsteps.run_in_workers`). The work is that of
    :func:`_command_steps` either way.
    """
    steps = _command_steps(
        factory,
        cache,
        query,
        auth_header,
        policy_key_header,
        body,
        learn,
        header_limits,
        read_factory,
    )
    del body  # (the steps have it, and let go of it once the request is decoded)
    return start(steps) if suspend else run_blocking(steps)


def _command_steps(
    factory: sessionmaker[Session],
    cache: AuthCache,
    query: EasQuery,
    auth_header: str | None,
    policy_key_header: str | None,
    body: bytes | RequestBody,
    learn: LearnQueue | None,
    header_limits: HeaderLimits,
    read_factory: sessionmaker[Session] | None,
) -> Steps[tuple[bytes, bool]]:
    """The work of :func:`_process_command`, as steps (it may wait for a large-message slot).

    ``body`` is the request body, or the :class:`~pyexchangeserver.accesslog.RequestBody` holder
    the transport hands it over in: the bytes are decoded and then let go of, here and in the
    caller, so that once the request is decoded the message of a SendMail is alive ONCE, as the
    ``Mime`` of the tree (a slice of the body: a copy), and not a second time as the body.

    ``learn`` is where the handler records Junk moves for rspamd; the caller dispatches it once
    this has returned, i.e. after the request's transaction committed.

    A command that registered a :class:`Preparer` (the sends) does its expensive work first, with
    no write transaction open (:func:`_prepare`), and its handler gets the result as
    :attr:`EasContext.prepared`; the write transaction then only checks what may have changed in
    between and stores what was prepared. ``read_factory`` is the read-only session factory the
    preparation reads through; ``None`` reads through ``factory`` (the read then takes the write
    lock briefly, as every read always did). The write phase is the same for every command: sign
    in again (the verified-credential cache answers), the device identity's Status, the device
    row, the policy key, the handler. A request that draws one of those Statuses is not prepared:
    the write phase answers it, as it always did.
    """
    wire = body.take() if isinstance(body, RequestBody) else body
    request_tree = decode(wire) if wire else None
    # Nothing here keeps the bytes of the request from now on: not this function's own argument
    # and local, and not the caller's (it holds the holder, which is empty).
    del wire, body
    preparer = PREPARERS.get(query.command)
    with ExitStack() as held:  # what a send holds until its commit is over
        prepared = None
        if (
            preparer is not None
            and _device_field_error(query) is None
            and (preparer.applies is None or preparer.applies(request_tree))
        ):
            reader = read_factory if read_factory is not None else factory
            prepared = yield from _prepare(
                preparer,
                reader,
                cache,
                query,
                auth_header,
                request_tree,
                header_limits,
                policy_key_header,
                held,
            )
        with session_scope(factory) as session:
            # What this transaction records of a meeting's REQUEST or CANCEL and of an OOF reply is
            # composed below, once it has committed.
            from ..pendingsend import compose_after_commit  # (imported with its one use)

            compose_after_commit(session)
            user = authenticate(session, parse_basic_auth(auth_header), cache)
            field_error = _device_field_error(query)
            if field_error is not None:
                return encode(
                    field_error
                ), False  # before get_or_create_device: no row for bad identities
            device = get_or_create_device(session, user, query)
            handler = REGISTRY.get(query.command)
            if handler is None:
                raise CommandNotImplementedError(query.command)
            if query.command != "Provision" and stale_policy_key(device, query, policy_key_header):
                return encode(_policy_error(query.command)), False
            context = EasContext(
                session,
                user,
                device,
                query,
                request_tree,
                learn=learn,
                header_limits=header_limits,
                prepared=prepared,
            )
            response = handler(context)
        # Committed. Nothing reads what the send prepared (the wire message and the reading of it)
        # or the request it came in any more: the handler has answered, and the rows are stored.
        # They are let go of HERE, in the send's slot and before the composing below, and not when
        # this function returns, after the slot is given back: a message
        # of megabytes would otherwise stand beside the composition of a rule's forward and stay
        # until the request ended, past the slot, for the allocator to give back later. (The
        # session's notes of the sends the delivery recorded hold the bytes THEY need.)
        prepared = None
        context.prepared = None
        context.request = None
        request_tree = None
        # A rule's forward that the local delivery of a send fired was only recorded in it
        # composed here, inside the send's own slot (or, for a message
        # that took none, waiting for the one it needs on the event loop, like the send did).
        from ..pendingsend import compose_pending_sends_steps  # (imported with its one use)

        yield from compose_pending_sends_steps(factory, session, reader=read_factory)
    return (encode(response) if response is not None else b""), context.reinitialize


def build_eas_app(
    factory: sessionmaker[Session],
    *,
    read_factory: sessionmaker[Session] | None = None,
    auth_cache: AuthCache | None = None,
    bus: NotificationBus | None = None,
    max_body_bytes: int = DEFAULT_HTTP_MAX_BODY_BYTES,
    guard: HttpAuthGuard | None = None,
    rspamd: RspamdClient | None = None,
    header_limits: HeaderLimits | None = None,
) -> web.Application:
    """Build an aiohttp application serving the EAS endpoint.

    ``read_factory`` makes sessions over the read-only engine
    (:func:`~pyexchangeserver.store.create_read_only_engine`): the sign-in check every request
    starts with, and the read-only look-up a send prepares itself from, go through it and never
    ask for the database's one write lock. ``None`` (the default) reads through ``factory``, so
    every other caller works as it always did, the read taking the write lock for a moment.

    ``max_body_bytes`` is the request-body cap (aiohttp ``client_max_size``) for
    the whole application — this is also the app EWS and Autodiscover are
    mounted on in ``__main__``. aiohttp's own 1 MiB default would 413 any
    SendMail/Sync carrying a phone photo.

    ``guard`` applies the shared per-client-IP auth-failure limiter behind the
    trusted reverse proxy (``httpguard``); ``None`` (the default) is the inert
    guard, i.e. no limiting.

    ``rspamd`` teaches the content spam filter from the user's own Junk moves (MoveItems into /
    out of Junk), in the background after the response is computed; ``None`` (the default, and
    what an empty ``PYEXCHANGE_RSPAMD_URL`` gives) leaves every command exactly as it was.

    ``header_limits`` is what SendMail / SmartReply / SmartForward (and a draft the phone saves)
    refuse a message over; ``None`` is Exchange's defaults.
    """
    limits = header_limits if header_limits is not None else DEFAULT_LIMITS
    reader = read_factory if read_factory is not None else factory
    cache = auth_cache or AuthCache()
    auth_guard = guard if guard is not None else HttpAuthGuard()
    notification_bus = bus or NotificationBus()
    ping_registry = PingRegistry()  # the Ping each device holds: a newer one ends the older

    async def handle_options(_request: web.Request) -> web.Response:
        return web.Response(headers=_options_headers())

    async def handle_post(request: web.Request) -> web.Response:
        auth_header = request.headers.get("Authorization")
        policy_key_header = request.headers.get(POLICY_KEY_HEADER)
        record = access_record(request)
        try:
            query = parse_query(request.rel_url.raw_query_string)
        except EasQueryError as exc:
            return web.Response(status=400, text=str(exc))
        # The plain-text query form carries the protocol version only in the MS-ASProtocolVersion
        # header ([MS-ASHTTP] 2.2.1.1.2.6); the base64 form carries it in its own version byte,
        # which wins. Reading it here makes the version-gated behaviour (16.x meeting mail, the
        # calendar ghosting, MeetingResponse) follow what the client asked for instead of
        # assuming the server's own 16.1.
        if query.protocol_version is None:
            header_version = request.headers.get("MS-ASProtocolVersion", "").strip()
            if header_version:
                query.protocol_version = header_version
        # Access-log fields.
        record.cmd = query.command
        record.device_type = query.device_type
        record.device_id = query.device_id
        record.ver = query.protocol_version
        # [MS-ASHTTP] R176/R188/R177: a protocol version outside the advertised set draws HTTP
        # 400 Bad Request -- before auth or dispatch, and on every attempt, not just the first.
        # A plain-text query that names no version at all stays accepted (None).
        if query.protocol_version is not None and query.protocol_version not in SUPPORTED_VERSIONS:
            return web.Response(
                status=400, text=f"unsupported protocol version: {query.protocol_version}"
            )

        # Authenticate BEFORE reading the body: with a large request cap, an
        # unauthenticated client must not be able to make the server buffer it. The checks of
        # one client address run one at a time, so each sees the block the one before it caused.
        try:
            async with auth_guard.turn(request, auth_header, cache):
                with auth_guard.attempt(request, record, auth_header):
                    record.user = await run_signin(check_credentials, reader, cache, auth_header)
        except SigninBusyError:
            return web.Response(status=503, headers={"Retry-After": "5"})
        except AuthError:
            return web.Response(
                status=401, headers={"WWW-Authenticate": 'Basic realm="ActiveSync"'}
            )
        # The front door: a body of 16 MiB or more is read when fewer than
        # two such requests are in progress, waited for here on the
        # event loop (never in a worker thread), after the sign-in check above and held until the
        # response is computed. Smaller bodies never wait. A body of no declared size (chunked,
        # compressed) waits too, but gives the turn back as soon as it is in and small: a Ping must
        # not hold it for its heartbeat. See :class:`~pyexchangeserver.httpguard.FrontDoor`.
        async with huge_request_turn(request) as turn:
            # The body has no name but this holder from here on: the worker thread takes the bytes
            # out of it to decode them and nothing else keeps them (see keep_request_body for
            # the access record's).
            body = RequestBody(await read_request_body(request))
            turn.body_read(body.size)
            keep_request_body(request, record, body)

            reinitialize = False
            try:
                if query.command == "Ping":
                    payload = await run_ping(
                        factory,
                        cache,
                        notification_bus,
                        query,
                        auth_header,
                        policy_key_header,
                        body.take(),
                        connected=lambda: _still_connected(request),
                        pings=ping_registry,
                    )
                else:
                    learn = LearnQueue() if rspamd is not None else None
                    # (a send that needs a large-message slot is suspended in its worker, which is
                    # free while the wait for the slot is made here, on the loop)
                    payload, reinitialize = await run_in_workers(
                        _process_command,
                        factory,
                        cache,
                        query,
                        auth_header,
                        policy_key_header,
                        body,
                        learn,
                        limits,
                        reader,
                        suspend=True,
                    )
                    if rspamd is not None and learn is not None:
                        rspamd.dispatch(learn)  # committed: now teach it, without waiting
            except AuthError:
                return web.Response(
                    status=401, headers={"WWW-Authenticate": 'Basic realm="ActiveSync"'}
                )
            except TooManyPingsError as exc:
                # The throttling answer ([MS-ASHTTP] 2.2.2.1.1): not Status 1, which the client
                # would re-issue at once, and not an older Ping ended in its place.
                return web.Response(
                    status=503,
                    text=str(exc),
                    headers={"Retry-After": str(PING_RETRY_AFTER_SECONDS)},
                )
            except (EasQueryError, WbxmlError) as exc:
                return web.Response(status=400, text=str(exc))
            except CommandNotImplementedError as exc:
                return web.Response(status=501, text=f"command not implemented: {exc}")
            headers: dict[str, str] = {}
            if reinitialize:
                # [MS-ASHTTP] 3.2.5.1 (R1202): when the client asks to synchronize the folder
                # hierarchy with SyncKey 0, or the server requires it to reinitialize its
                # synchronization state, the response carries X-MS-RP (the supported-versions list),
                # MS-ASProtocolCommands and MS-ASProtocolVersions. The presence of X-MS-RP TELLS the
                # client to discard its local data and resynchronize ([MS-ASHTTP] 2.2.2.1.2.9,
                # 3.1.5.1: "MUST reinitialize", ignorable only on a SyncKey-0 FolderSync), so an
                # ordinary delta FolderSync -- and every other command -- stays header-minimal, as
                # Exchange's is.
                options = _options_headers()
                headers = {
                    "X-MS-RP": options["MS-ASProtocolVersions"],
                    "MS-ASProtocolCommands": options["MS-ASProtocolCommands"],
                    "MS-ASProtocolVersions": options["MS-ASProtocolVersions"],
                }
            response = web.Response(body=payload, content_type=WBXML_CONTENT_TYPE, headers=headers)
            # [MS-ASHTTP] R197/R214: a request advertising Accept-Encoding: gzip
            # gets a gzip-encoded response; R412/R215: without it, Content-Encoding
            # stays absent. Forced gzip rather than aiohttp negotiation, which
            # prefers deflate when a client accepts both.
            if "gzip" in request.headers.get("Accept-Encoding", "").lower():
                response.enable_compression(web.ContentCoding.gzip)
            return response

    async def wake_long_polls(_app: web.Application) -> None:
        # on_shutdown runs before aiohttp waits for in-flight handlers: release every
        # Ping so it answers now rather than at its heartbeat (up to an hour).
        notification_bus.shutdown()

    # Every committed change to a mailbox -- from any protocol, on whatever thread the store work
    # ran -- wakes the long-polls watching it; the listener is released with
    # the application.
    remove_commit_listener = add_commit_listener(
        factory,
        lambda mailboxes: notification_bus.publish(mailbox_changed_key(m) for m in mailboxes),
    )

    async def release_commit_listener(_app: web.Application) -> None:
        remove_commit_listener()

    app = web.Application(client_max_size=max_body_bytes)
    install_access_log(app)
    app[BUS_KEY] = notification_bus
    app[PINGS_KEY] = ping_registry
    app.on_shutdown.append(wake_long_polls)
    app.on_cleanup.append(release_commit_listener)
    app.router.add_route("OPTIONS", EAS_PATH, handle_options)
    app.router.add_route("POST", EAS_PATH, handle_post)
    return app
