"""The EWS HTTP endpoint (``/EWS/Exchange.asmx``).

Handles the OPTIONS probe and POST SOAP dispatch: Basic auth (the same
cached-credential scheme as EAS), envelope parsing, body-name dispatch to the
operation registry, and the fixed ServerVersionInfo response header. Operations
run off the event loop via a thread executor, exactly like ordinary EAS
commands; so does the one parse of the request body (bounded in elements and
nesting by :func:`pyexchangeserver.ews.soap.parse_envelope`).

HTTP status mapping: bad/missing credentials -> 401 (Basic challenge);
malformed XML / not-an-envelope / past the parse bounds -> 400; a well-formed
request naming an in-contract-but-unregistered operation -> a typed
``ErrorInvalidRequest`` ResponseMessage at HTTP 200 (a deliberate divergence
from real Exchange, which returns a ``soap:Client`` fault, chosen to stop
matrix-client retry loops — not settled).

An operation that registered a :class:`~pyexchangeserver.ews.operations.base.Preparer` (CreateItem,
for the messages it sends or saves as MIME) does its expensive work first, with no write transaction
open (:func:`_prepare`): a read-only session authenticates the caller, resolves the access context
and runs the operation's read step, and is closed before the compute step runs with no session at
all. The handler's write transaction then only checks what may have changed in between and stores
what was prepared.

One operation is not threaded: a ``GetStreamingEvents`` request carrying a
strictly-positive ``ConnectionTimeout`` is diverted, before dispatch, onto
:func:`pyexchangeserver.ews.operations.notification.run_streaming_events` — a
parallel async branch that holds the connection open as a chunked
``aiohttp.web.StreamResponse`` long-poll ([MS-OXWSNTIF]) instead of the ordinary
threaded-dispatch buffered path. Every other request, including
GetStreamingEvents with no usable ConnectionTimeout, is unaffected. Such a stream beyond its
account's or the server's cap is refused with 503 and a ``Retry-After`` (``StreamAdmission``).
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from xml.etree.ElementTree import Element

from aiohttp import web
from sqlalchemy.orm import Session, sessionmaker

from ..accesslog import (
    RequestBody,
    access_record,
    error_codes_from_envelope,
    install_access_log,
    keep_request_body,
    read_request_body,
)
from ..config import DEFAULT_HTTP_MAX_BODY_BYTES, Config
from ..eas.auth import (
    AuthCache,
    AuthError,
    SigninBusyError,
    authenticate,
    check_credentials,
    parse_basic_auth,
    run_signin,
)
from ..httpguard import HttpAuthGuard, huge_request_turn
from ..rspamd import LearnQueue, RspamdClient
from ..slotsteps import Steps, need_slot, run_blocking, run_in_workers, start
from ..store import session_scope
from .access import ImpersonationDeniedError, build_access_context
from .folders import folder_lookup_context
from .operations import (
    PREPARERS,
    REGISTRY,
    STEPPED,
    EwsContext,
    EwsReadContext,
    Preparer,
    mailbox_for,
)
from .operations.notification import (
    STREAM_ADMISSION_KEY,
    STREAMING_SHUTDOWN_KEY,
    StreamAdmission,
    run_streaming_events,
    streaming_connection_timeout_minutes,
)
from .soap import (
    RequestHeader,
    SoapParseError,
    build_fault,
    build_response_envelope,
    local_name,
    parse_envelope,
    typed_error_response,
)

EWS_PATH = "/EWS/Exchange.asmx"
SOAP_CONTENT_TYPE = "text/xml"


class OperationNotSupportedError(Exception):
    """A well-formed request naming an operation this server does not implement."""


def _parse_request(body: bytes | RequestBody) -> tuple[RequestHeader, Element, int | None]:
    """Parse one SOAP request (runs in a thread): its header fields, its operation element and,
    for a GetStreamingEvents long-poll, the ``ConnectionTimeout`` in minutes (``None`` for every
    other request, and for a GetStreamingEvents without a usable timeout).

    The one parse of the body: :func:`parse_envelope` bounds the work and lets the event loop run
    while it goes on, and both ways the request can be answered start from its result. ``body`` is
    the request body, or the :class:`~pyexchangeserver.accesslog.RequestBody` holder the transport
    hands it over in: once the XML is read the bytes are let go of, here and in the caller (the
    base64 text of a message the XML carries is 1.33 x the message, and the body is another 1.33 x
    beside it for the rest of the request)."""
    data = body.take() if isinstance(body, RequestBody) else body
    header, request = parse_envelope(data)
    del data, body
    timeout_minutes = (
        streaming_connection_timeout_minutes(request)
        if local_name(request.tag) == "GetStreamingEvents"
        else None
    )
    return header, request, timeout_minutes


def _prepare(
    preparer: Preparer,
    name: str,
    reader: sessionmaker[Session],
    cache: AuthCache,
    auth_header: str | None,
    header: RequestHeader,
    request: Element,
    config: Config | None,
    user_agent: str | None,
    held: ExitStack,
) -> Steps[object | None]:
    """The first two phases of an operation that prepares its work (:class:`Preparer`): what the
    handler is given as :attr:`EwsContext.prepared`, or ``None`` when there is nothing to prepare.

    A read-only session (``reader``) authenticates the caller (an :class:`AuthError` is still a
    401), resolves the principal's mailbox and the request's access context (a denied
    ExchangeImpersonation is still the fault :func:`add_ews_routes` makes of
    :class:`ImpersonationDeniedError`) and gives the read step the request. The session is closed
    before anything is computed: the work takes as long as the message is large, and a read
    snapshot held through it would stop every checkpoint. The compute step then has no session at
    all, and holds on ``held`` whatever must stay held until the write transaction is over.

    Between the read and the rest a large message waits for its slot (``yield from need_slot``,
    sized by the preparer's ``weigh``): these are steps, so that whoever runs them waits on the
    event loop, with the worker free and nothing open. An operation with
    a load step (SendItem) has it run next, with no session open, and only then reads what is large,
    in short read-only sessions of its own made by ``reader``.
    """
    with reader() as session:
        user = authenticate(session, parse_basic_auth(auth_header), cache)
        principal_mailbox = mailbox_for(session, user)
        access = build_access_context(session, user, principal_mailbox, header)
        with folder_lookup_context(name, user.primary_address, user_agent):
            facts = preparer.read(EwsReadContext(session, user, access, request, header, config))
    if facts is None:
        return None
    if preparer.weigh is not None:
        yield from need_slot(preparer.weigh(facts))
    if preparer.load is not None:
        # (the load step reads what is large through short read-only sessions of its own: the
        # one above is closed)
        facts = preparer.load(facts, reader, held)
    return preparer.compute(facts, held)


def _client_label(ip: str | None, request: web.Request) -> str:
    """Who is asking, for a notice mail: the client address and its User-Agent, bounded."""
    agent = request.headers.get("User-Agent", "")
    return f"{ip or 'an unknown address'} ({agent})" if agent else (ip or "an unknown address")


def _process_request(
    factory: sessionmaker[Session],
    cache: AuthCache,
    auth_header: str | None,
    header: RequestHeader,
    request: Element,
    config: Config | None = None,
    learn: LearnQueue | None = None,
    user_agent: str | None = None,
    read_factory: sessionmaker[Session] | None = None,
    *,
    suspend: bool = False,
    client: str = "",
) -> str:
    """Processing for one parsed SOAP request, in the calling thread (a worker of the default
    executor, for the transport).

    ``suspend`` is how a send waits for its large-message slot. False:
    the request runs to its end in this thread, which waits for the slot itself if it needs one (a
    caller with no event loop, a test). True, the transport's way: if the request needs a slot this
    raises :class:`~pyexchangeserver.slotsteps.SlotWaitError` as soon as it knows the size (the
    worker is free, nothing is open), and the transport waits on the event loop and has the rest
    run in a worker, inside the slot (:func:`~pyexchangeserver.slotsteps.run_in_workers`). The
    work is that of :func:`_request_steps` either way.
    """
    steps = _request_steps(
        factory,
        cache,
        auth_header,
        header,
        request,
        config,
        learn,
        user_agent,
        read_factory,
        client,
    )
    return start(steps) if suspend else run_blocking(steps)


def _request_steps(
    factory: sessionmaker[Session],
    cache: AuthCache,
    auth_header: str | None,
    header: RequestHeader,
    request: Element,
    config: Config | None,
    learn: LearnQueue | None,
    user_agent: str | None,
    read_factory: sessionmaker[Session] | None,
    client: str = "",
) -> Steps[str]:
    """The work of :func:`_process_request`, as steps (it may wait for a large-message slot).

    ``header`` and ``request`` (the operation element) are what :func:`_parse_request` made of
    the body. ``learn`` is where the handler records Junk moves for rspamd; the caller dispatches
    it once this has returned, i.e. after the request's transaction committed. ``user_agent`` only
    labels the log line for a DistinguishedFolderId that does not resolve.

    An operation that registered a :class:`Preparer` does its expensive work first, with no write
    transaction open (:func:`_prepare`), and its handler gets the result as
    :attr:`EwsContext.prepared`; the write transaction then only checks what may have changed in
    between and stores what was prepared. ``read_factory`` is the read-only session factory the
    preparation reads through; ``None`` reads through ``factory`` (the read then takes the write
    lock briefly, as every read always did). The write phase is the same for every operation:
    sign in again (the verified-credential cache answers), the handler's lookup, the access
    context, the handler. A handler that is also written as steps (``STEPPED``: UpdateItem's
    sending dispositions) may wait for a slot in the middle of its work, after it has committed an
    edit, and is run so.
    """
    name = local_name(request.tag)
    preparer = PREPARERS.get(name)
    with ExitStack() as held:  # what a send holds until its commit is over
        prepared = None
        if preparer is not None:
            reader = read_factory if read_factory is not None else factory
            prepared = yield from _prepare(
                preparer,
                name,
                reader,
                cache,
                auth_header,
                header,
                request,
                config,
                user_agent,
                held,
            )
        with session_scope(factory) as session:
            # What this transaction records of a meeting's REQUEST or CANCEL and of an OOF reply is
            # composed below, once it has committed.
            from ..pendingsend import compose_after_commit  # (imported with its one use)

            compose_after_commit(session)
            user = authenticate(session, parse_basic_auth(auth_header), cache)
            handler = REGISTRY.get(name)
            if handler is None:
                raise OperationNotSupportedError(name)
            # The authenticated principal owns exactly one mailbox today; delegation
            # (Phase 5) will resolve a different effective mailbox from the request's
            # ExchangeImpersonation header inside build_access_context.
            principal_mailbox = mailbox_for(session, user)
            access = build_access_context(session, user, principal_mailbox, header)
            with folder_lookup_context(name, user.primary_address, user_agent):
                context = EwsContext(
                    session=session,
                    user=user,
                    mailbox=access.effective_mailbox,
                    access=access,
                    request=request,
                    header=header,
                    config=config,
                    learn=learn,
                    prepared=prepared,
                    factory=factory,
                    read_factory=read_factory,
                    client=client,
                )
                stepped = STEPPED.get(name)
                if stepped is not None:
                    body_xml = yield from stepped(context)
                else:
                    body_xml = handler(context)
                # (this frame outlives the handler, to the end of the request: the context holds
                # what the send prepared, and no name here may keep it alive past the next lines)
                del context
        # Committed. What the send prepared (the wire message and the reading of it) is read by
        # nobody any more: the handler has answered and the rows are stored. It is let go of HERE,
        # in the send's slot and before the composing below, and not when this function returns,
        # after the slot is given back. (The session's notes of the
        # sends the delivery recorded hold the bytes THEY need.)
        prepared = None
        # A rule's forward that the local delivery of a send fired was only recorded in it
        # composed here, inside the send's own slot (or, for a message
        # that took none, waiting for the one it needs on the event loop, like the send did).
        from ..pendingsend import compose_pending_sends_steps  # (imported with its one use)

        yield from compose_pending_sends_steps(factory, session, config=config, reader=read_factory)
    return build_response_envelope(body_xml)


def add_ews_routes(
    app: web.Application,
    factory: sessionmaker[Session],
    *,
    read_factory: sessionmaker[Session] | None = None,
    auth_cache: AuthCache | None = None,
    external_host: str | None = None,
    config: Config | None = None,
    guard: HttpAuthGuard | None = None,
    rspamd: RspamdClient | None = None,
) -> None:
    """Register the case-insensitive EWS OPTIONS/POST routes on ``app``.

    ``read_factory`` makes sessions over the read-only engine
    (:func:`~pyexchangeserver.store.create_read_only_engine`): the sign-in check every request
    starts with, and the read-only look-up a CreateItem prepares its messages from, go through it
    and never ask for the database's one write lock. ``None`` (the default) reads through
    ``factory``, so every other caller works as it always did, the read taking the write lock for a
    moment.

    ``external_host`` is reserved for operations that advertise absolute URLs
    (OOF, attachment proxies); the current operation set does not emit any.
    ``config`` is threaded into every dispatched :class:`EwsContext` — it gates
    SRS-dependent write-path behaviour (e.g. admitting RedirectToRecipients
    inbox-rule actions only when SRS is configured). ``None`` (the default)
    preserves prior config-less behaviour. ``guard`` applies the shared
    per-client-IP auth-failure limiter behind the trusted reverse proxy
    (``httpguard``); ``None`` is the inert guard, i.e. no limiting. ``rspamd`` teaches the
    content spam filter from the user's own Junk moves (MoveItem into / out of Junk,
    MarkAsJunk), in the background after the response is computed; ``None`` leaves every
    operation exactly as it was.
    """
    del external_host  # reserved; see docstring
    reader = read_factory if read_factory is not None else factory
    cache = auth_cache or AuthCache()
    auth_guard = guard if guard is not None else HttpAuthGuard()
    install_access_log(app)

    # Wake every open GetStreamingEvents when the service shuts down: on_shutdown
    # runs before aiohttp waits for in-flight handlers, so each stream sends its
    # Closed chunk and ends now rather than at its ConnectionTimeout.
    stopping = asyncio.Event()
    app[STREAMING_SHUTDOWN_KEY] = stopping

    async def wake_streams(_app: web.Application) -> None:
        stopping.set()

    app.on_shutdown.append(wake_streams)
    # Who holds the open streams, for the cap per account and the cap in all.
    app[STREAM_ADMISSION_KEY] = StreamAdmission()

    def _xml(text: str, *, status: int = 200) -> web.Response:
        return web.Response(
            text=text, status=status, content_type=SOAP_CONTENT_TYPE, charset="utf-8"
        )

    async def handle_options(_request: web.Request) -> web.Response:
        return web.Response(headers={"Allow": "OPTIONS,POST", "Public": "OPTIONS,POST"})

    async def handle_post(request: web.Request) -> web.StreamResponse:
        auth_header = request.headers.get("Authorization")
        record = access_record(request)
        # Authenticate the caller BEFORE reading the body: with a large request
        # cap, an unauthenticated client must not be able to make the server
        # buffer it. ExchangeImpersonation needs the SOAP header, so it is still
        # resolved after the read, inside _process_request. The checks of one client address
        # run one at a time, so each sees the block the one before it caused.
        try:
            async with auth_guard.turn(request, auth_header, cache):
                with auth_guard.attempt(request, record, auth_header):
                    # in the sign-in pool, not the shared default executor (a flood of bad logins
                    # must not hold the workers every request, delivery and send needs)
                    record.user = await run_signin(check_credentials, reader, cache, auth_header)
        except SigninBusyError:
            return web.Response(status=503, headers={"Retry-After": "5"})
        except AuthError:
            return web.Response(
                status=401, headers={"WWW-Authenticate": 'Basic realm="pyexchangeserver"'}
            )
        # The front door: a body of 16 MiB or more is read when fewer than
        # two such requests are in progress, waited for here on the
        # event loop (never in a worker thread), after the sign-in check above and held until the
        # response is computed. Smaller bodies never wait. A body of no declared size (chunked,
        # compressed) waits too, but gives the turn back as soon as it is in and small: a
        # GetStreamingEvents must not hold it for its whole stream. See
        # :class:`~pyexchangeserver.httpguard.FrontDoor`.
        async with huge_request_turn(request) as turn:
            # The body has no name but this holder from here on: the worker thread takes the bytes
            # out of it to parse them and nothing else keeps them (see keep_request_body for the
            # access record's).
            body = RequestBody(await read_request_body(request))
            turn.body_read(body.size)
            keep_request_body(request, record, body)
            try:
                # The ONE parse of the body, in a worker thread (a request of millions of elements
                # must not hold the event loop). Its result decides whether this is a true
                # GetStreamingEvents long-poll (a parallel async branch that returns its own
                # StreamResponse) or an ordinary request (the ONE existing threaded-dispatch
                # buffered path, which starts from the same tree). Doing this inside the same try
                # block means a malformed body here still maps to the same buffered 400 below, not
                # a special case.
                header, op_element, timeout_minutes = await asyncio.to_thread(_parse_request, body)
                record.ops = list(header.operations)
                record.ver = header.request_server_version
                if timeout_minutes is not None:
                    # Authenticates (and resolves impersonation) itself, BEFORE
                    # preparing the streamed response, so AuthError/
                    # ImpersonationDeniedError below still apply — see
                    # run_streaming_events's docstring.
                    return await run_streaming_events(
                        request, factory, cache, auth_header, header, op_element, timeout_minutes
                    )
                learn = LearnQueue() if rspamd is not None else None
                # (a send that needs a large-message slot is suspended in its worker, which is
                # free while the wait for the slot is made here, on the loop)
                envelope = await run_in_workers(
                    _process_request,
                    factory,
                    cache,
                    auth_header,
                    header,
                    op_element,
                    config,
                    learn,
                    request.headers.get("User-Agent"),
                    reader,
                    suspend=True,
                    client=_client_label(record.ip or request.remote, request),
                )
                if rspamd is not None and learn is not None:
                    rspamd.dispatch(learn)  # committed: now teach it, without waiting
                record.add_errors(error_codes_from_envelope(envelope))
            except AuthError:
                return web.Response(
                    status=401, headers={"WWW-Authenticate": 'Basic realm="pyexchangeserver"'}
                )
            except SoapParseError as exc:
                return web.Response(status=400, text=str(exc))
            except OperationNotSupportedError as exc:
                # In-contract-but-unregistered op: a typed HTTP-200 ResponseMessage
                # (ResponseClass="Error", ErrorInvalidRequest) instead of a bare
                # soap:Client fault, to stop matrix-client (macOS-EWS / Outlook-for-Mac)
                # retry loops. Not settled.
                unsupported = build_response_envelope(
                    typed_error_response(str(exc), message_text=f"Operation not supported: {exc}")
                )
                record.add_errors(error_codes_from_envelope(unsupported))
                return _xml(unsupported)
            except ImpersonationDeniedError as exc:
                # A basic untyped fault (build_fault, soap.py) — the typed MS-OXWSCDATA
                # detail was never built; if the graceful-degradation contract row
                # (unknown-operation shape — not settled;
                # resolve against a real macOS capture) is ever built, it should absorb
                # this fault path and the deferred #24 attachment error-path in one pass.
                fault = build_fault("soap:Sender", f"ErrorImpersonateUserDenied: {exc}")
                record.add_error("ErrorImpersonateUserDenied")
                return _xml(fault, status=500)
            return _xml(envelope)

    # The endpoint path is conventional, not case-normative — clients have been
    # observed requesting /EWS/Exchange.asmx and /ews/exchange.asmx alike.
    pattern = r"/{ews:(?i:ews)}/{asmx:(?i:exchange\.asmx)}"
    app.router.add_route("OPTIONS", pattern, handle_options)
    app.router.add_route("POST", pattern, handle_post)


def build_ews_app(
    factory: sessionmaker[Session],
    *,
    read_factory: sessionmaker[Session] | None = None,
    auth_cache: AuthCache | None = None,
    external_host: str | None = None,
    config: Config | None = None,
    guard: HttpAuthGuard | None = None,
    rspamd: RspamdClient | None = None,
) -> web.Application:
    """Build a standalone aiohttp application serving only the EWS endpoint.

    The request-body cap comes from ``config.http_max_body_bytes`` (default
    64 MiB when ``config`` is ``None``) rather than aiohttp's 1 MiB default.
    """
    max_body = config.http_max_body_bytes if config else DEFAULT_HTTP_MAX_BODY_BYTES
    app = web.Application(client_max_size=max_body)
    add_ews_routes(
        app,
        factory,
        read_factory=read_factory,
        auth_cache=auth_cache,
        external_host=external_host,
        config=config,
        guard=guard,
        rspamd=rspamd,
    )
    return app
