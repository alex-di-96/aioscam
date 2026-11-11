"""
Aiohttp helpers for Max WebApp request handling.

The mini-app frontend sends ``window.WebApp.initData`` to the bot's
HTTP API. Use :func:`get_init_data` to extract and validate it from
an incoming aiohttp request, or :class:`WebAppMiddleware` to validate
automatically on all (or selected) routes.

Usage — per-handler::

    async def profile(request: web.Request) -> web.Response:
        init_data = await get_init_data(request, bot_token=BOT_TOKEN)
        return web.json_response({"user_id": init_data.user.id})

Usage — middleware (validates every request to the app)::

    mw = WebAppMiddleware(bot_token=BOT_TOKEN)
    app = web.Application(middlewares=[mw])

    @routes.get("/profile")
    async def profile(request: web.Request) -> web.Response:
        init_data: WebAppInitData = request["webapp_init_data"]
        return web.json_response({"user_id": init_data.user.id})

InitData lookup order (first match wins):
    1. ``Authorization: MaxWebApp <initData>`` header
    2. ``X-Webapp-Init-Data: <initData>`` header
    3. ``?initData=<initData>`` query parameter (for EventSource / SSE)
    4. JSON body field ``initData`` or ``init_data``

CORS:
    Add :func:`cors_middleware` when the mini-app frontend is hosted
    on a different domain from the bot API server::

        app = web.Application(middlewares=[
            cors_middleware(allow_origins=["https://my-app.vercel.app"]),
            WebAppMiddleware(bot_token=BOT_TOKEN),
        ])

Landing page:
    Use :class:`HomePage` to serve the bot's HTTP root with a generic,
    framework-provided page instead of a hand-written ``index.html`` or a
    raw ``/api/*`` response — it works without JS (plain "Open in Max"
    link) and doesn't expose any sign of the API surface to a plain
    visitor or scanner::

        app.router.add_get("/", HomePage(bot).handler)

Hiding /api/* from scanners:
    ``WebAppMiddleware`` already returns 404 (not 401) when a request has
    no initData attempt at all, so blind probing of ``/api/*`` paths looks
    identical to a route that doesn't exist. For stronger masking, move the
    API off the well-known ``/api`` prefix and add a :class:`WebAppFailGuard`
    to 404 out repeat offenders::

        guard = WebAppFailGuard(max_failures=20, window=60, ban_seconds=300)
        app = web.Application(middlewares=[
            WebAppMiddleware(bot_token=BOT_TOKEN, api_prefix="/a8f3e1", fail_guard=guard),
        ])

Sessions (short-lived keys that renew themselves):
    Checking initData on every request means a leaked string works until it
    expires, and a mini-app left open must be reopened when it does. Pass a
    :class:`~aioscam.webapp.session.WebAppSessionManager` and the middleware
    serves four extra endpoints itself, no routes to register::

        sessions = WebAppSessionManager(bot_token=BOT_TOKEN)
        app = web.Application(middlewares=[
            WebAppMiddleware(bot_token=BOT_TOKEN, sessions=sessions),
        ])

        POST {api_prefix}/session          initData -> session key (once per launch)
        POST {api_prefix}/session/refresh  key -> next key
        POST {api_prefix}/session/ticket   key -> single-use ticket for EventSource
        POST {api_prefix}/session/close    key -> session closed

    Every other request then carries ``Authorization: MaxSession <key>``
    (or ``?ticket=<ticket>`` for an event stream) and raw initData is no
    longer accepted there. ``examples/webapp/max-bridge.js`` has the page
    side: ``new MaxSession({ initData })``.

Event streams end with their credential:
    ``EventStreamManager.stream()`` closes a stream when the initData it was
    opened with expires, or when its session ends. The middleware and
    :func:`get_init_data` record that moment on the request, so existing
    handlers need no change.
"""

import logging
from typing import Callable, Iterable, Optional

from aiohttp import web

from aioscam.webapp.failguard import WebAppFailGuard, client_address, parse_trusted_proxies
from aioscam.webapp.homepage import HomePage
from aioscam.webapp.init_data import WebAppDataError, WebAppInitData, validate_init_data
from aioscam.webapp.session import (
    WebAppSession,
    WebAppSessionError,
    WebAppSessionManager,
    WebAppSessionRequiredError,
)

__all__ = [
    "cors_middleware",
    "get_init_data",
    "WebAppMiddleware",
    "webapp_auth_middleware",
    "HomePage",
    "WebAppFailGuard",
    "WebAppSessionManager",
    "client_address",
]

#: Request key: unix time after which the credential behind this request is
#: void (``None`` when it has no deadline). Read by EventStreamManager.stream.
AUTH_DEADLINE_KEY = "webapp_auth_deadline"
#: Request key: callable returning False once the session behind this request
#: has ended. Read by EventStreamManager.stream.
AUTH_ALIVE_KEY = "webapp_auth_alive"

_SESSION_SCHEME = "MaxSession "
# Keys must never be stored by a browser or an intermediate cache.
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}

logger = logging.getLogger(__name__)


def _auth_error_response(exc: WebAppDataError) -> web.Response:
    """
    Response for a failed initData check.

    * nothing was sent → 404, indistinguishable from an unknown route;
    * something was sent and rejected → 401 with a fixed text and a stable
      ``code`` (``invalid_signature`` / ``expired`` / ``malformed``).

    The body never contains ``str(exc)``: that text holds server-side hints
    and, for parse errors, used to quote attacker-supplied parameter names —
    a frontend that renders the error into the page would execute them.
    """
    if type(exc) is WebAppDataError:
        return web.json_response({"ok": False, "error": "Not Found"}, status=404)
    return web.json_response(
        {"ok": False, "error": exc.public_message, "code": exc.code},
        status=getattr(exc, "http_status", 401),
        headers=_NO_STORE,
    )


_CORS_HEADERS = (
    "Content-Type",
    "Authorization",
    "X-Webapp-Init-Data",
)


def cors_middleware(
    allow_origins: Iterable[str] = ("*",),
    allow_methods: str = "GET, POST, OPTIONS",
    max_age: int = 600,
):
    """
    CORS middleware for aiohttp WebApp servers.

    Required when the mini-app frontend is served from a different
    domain than the bot API (e.g., frontend on Vercel, API on your VPS).

    Args:
        allow_origins: Allowed origins. Defaults to ``["*"]`` (open).
                       In production, restrict to your mini-app domain.
        allow_methods: Comma-separated allowed HTTP methods.
        max_age: Preflight cache duration in seconds.

    Usage::

        cors = cors_middleware(allow_origins=["https://my-app.vercel.app"])
        app = web.Application(middlewares=[cors, WebAppMiddleware(BOT_TOKEN)])
    """
    origins = list(allow_origins)

    @web.middleware
    async def _middleware(request: web.Request, handler):
        origin = request.headers.get("Origin", "")

        if origins == ["*"]:
            allow_origin = "*"
        elif origin in origins:
            allow_origin = origin
        else:
            allow_origin = ""

        # The answer depends on the Origin header unless every origin is allowed.
        vary = {} if allow_origin == "*" else {"Vary": "Origin"}

        # Handle preflight
        if request.method == "OPTIONS":
            headers = {
                "Access-Control-Allow-Methods": allow_methods,
                "Access-Control-Allow-Headers": ", ".join(_CORS_HEADERS),
                "Access-Control-Max-Age": str(max_age),
                **vary,
            }
            if allow_origin:  # an origin that is not allowed gets no CORS grant
                headers["Access-Control-Allow-Origin"] = allow_origin
            return web.Response(status=204, headers=headers)

        response = await handler(request)

        if allow_origin:
            response.headers["Access-Control-Allow-Origin"] = allow_origin
            response.headers["Access-Control-Allow-Headers"] = ", ".join(_CORS_HEADERS)
        response.headers.update(vary)

        return response

    return _middleware


async def get_init_data(
    request: web.Request,
    bot_token: str,
    max_age: int = 86400,
) -> WebAppInitData:
    """
    Extract and validate initData from an aiohttp request.

    Args:
        request: Incoming aiohttp :class:`web.Request`
        bot_token: Bot token (``MAX_BOT_TOKEN``)
        max_age: Maximum allowed data age in seconds. Pass 0 to skip.

    Returns:
        Validated :class:`WebAppInitData`

    Raises:
        WebAppDataError: If initData is missing (bare ``WebAppDataError``,
            no subclass — callers can use this to tell "nothing was sent"
            apart from "something was sent but invalid")
        WebAppSignatureError, WebAppExpiredError, WebAppMissingFieldError,
        WebAppParseError: If initData was present but failed validation
            (all subclasses of ``WebAppDataError``)
    """
    raw: Optional[str] = _extract_raw(request)

    if raw is None:
        try:
            body = await request.json()
            raw = body.get("initData") or body.get("init_data")
        except Exception:
            pass

    if not raw:
        raise WebAppDataError("initData not found in request headers or body")

    init_data = validate_init_data(raw, bot_token, max_age)
    # A stream opened now must not outlive the string that authorised it.
    _remember_auth(request, deadline=init_data.auth_date + max_age if max_age else None)
    return init_data


def _remember_auth(
    request: web.Request,
    deadline: Optional[float] = None,
    alive: Optional[Callable[[], bool]] = None,
) -> None:
    """Record on the request when (and whether) its credential stops being valid."""
    try:
        request[AUTH_DEADLINE_KEY] = deadline
        request[AUTH_ALIVE_KEY] = alive
    except TypeError:
        pass  # a request stand-in without item assignment (tests, adapters)


def _extract_raw(request: web.Request, allow_query: bool = True) -> Optional[str]:
    """Extract raw initData string from headers or query (for EventSource)."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("MaxWebApp "):
        return auth[len("MaxWebApp "):]

    header = request.headers.get("X-Webapp-Init-Data", "")
    if header:
        return header

    # EventSource cannot set headers — allow query param for SSE endpoints
    if allow_query:
        query_val = request.rel_url.query.get("initData", "")
        if query_val:
            return query_val

    return None


def _session_key(request: web.Request) -> str:
    """Session key from ``Authorization: MaxSession <key>`` ('' when absent)."""
    auth = request.headers.get("Authorization", "")
    return auth[len(_SESSION_SCHEME):].strip() if auth.startswith(_SESSION_SCHEME) else ""


def _attach_session(request: web.Request, sessions: WebAppSessionManager, session: WebAppSession) -> None:
    """Make a session visible to handlers exactly like a validated initData."""
    request["webapp_init_data"] = session.init_data
    request["webapp_session"] = session
    # The stream ends at the session's age limit at the latest, and earlier
    # as soon as the page stops renewing or the session is closed.
    _remember_auth(request, deadline=session.expires_at, alive=lambda: sessions.is_alive(session))


async def _serve_session_endpoint(
    request: web.Request, sessions: WebAppSessionManager, action: str,
) -> web.Response:
    """
    The four session endpoints. Errors propagate as WebAppDataError and are
    turned into a response (and counted by the fail guard) by the caller.
    """
    if action == "":  # open
        # Only headers and the body: an initData in the URL would be written
        # to access logs, which is the leak sessions are meant to close.
        raw = _extract_raw(request, allow_query=False)
        if raw is None:
            try:
                body = await request.json()
                raw = body.get("initData") or body.get("init_data")
            except Exception:
                raw = None
        grant = await sessions.open(raw or "")
        return web.json_response(grant.as_dict(), headers=_NO_STORE)

    key = _session_key(request)
    if not key:
        raise WebAppDataError("session key not found in request headers")

    if action == "refresh":
        grant = await sessions.refresh(key)
        return web.json_response(grant.as_dict(), headers=_NO_STORE)
    if action == "ticket":
        ticket = sessions.issue_ticket(sessions.authenticate(key))
        return web.json_response(ticket.as_dict(), headers=_NO_STORE)
    # close — idempotent: closing what is already gone is still a success
    try:
        await sessions.revoke(sessions.authenticate(key))
    except WebAppSessionError:
        pass
    return web.json_response({"ok": True}, headers=_NO_STORE)


def WebAppMiddleware(
    bot_token: str,
    max_age: int = 86400,
    api_prefix: str = "/api",
    fail_guard: Optional[WebAppFailGuard] = None,
    trusted_proxies: Optional[Iterable[str]] = None,
    sessions: Optional[WebAppSessionManager] = None,
    allow_init_data: bool = False,
):
    """
    Configurable aiohttp middleware factory for Max WebApp auth.

    Validates initData on ``{api_prefix}/*`` requests and attaches
    :class:`WebAppInitData` to ``request["webapp_init_data"]``. Skips
    OPTIONS and any path that does not start with ``api_prefix``.

    Response codes are deliberately split so blind scanning can't tell
    "no route here" from "route exists, auth rejected":
        - 404 — no initData was sent at all (looks like a 404 for any path)
        - 401 — initData was sent but failed validation (bad signature,
          expired, malformed)

    Args:
        bot_token: Bot token used to verify the initData signature.
        max_age: Maximum allowed initData age in seconds. Pass 0 to skip.
        api_prefix: Path prefix to protect. Defaults to ``/api``; set it to
            an unguessable value (e.g. ``secrets.token_hex(8)``) to keep the
            API surface off wordlist-based scanners. Your frontend's fetch
            calls must then target the same prefix.
        fail_guard: Optional :class:`WebAppFailGuard` — when given, addresses
            that repeatedly fail auth get a flat 404 (no validation attempt)
            until their ban expires.
        trusted_proxies: Addresses or CIDR ranges of your reverse proxies
            (e.g. ``["127.0.0.1"]`` for nginx on the same host). Required for
            ``fail_guard`` behind a proxy: without it all requests appear to
            come from the proxy, and one scanner bans every user at once. The
            client address is then taken from ``X-Forwarded-For`` /
            ``X-Real-IP`` as set by those proxies only.
        sessions: Optional :class:`WebAppSessionManager`. With it the page
            exchanges initData for a short-lived key once and renews it while
            open (see the module docstring); ``request["webapp_session"]`` is
            set next to ``request["webapp_init_data"]``. ``max_age`` then
            matters only together with ``allow_init_data``.
        allow_init_data: Only with ``sessions``. ``False`` (default): raw
            initData is accepted solely for opening a session — otherwise a
            stolen string would bypass the sessions. ``True`` keeps accepting
            it on every route (within ``max_age``) while old copies of the
            page are still cached in clients; switch it off afterwards.

    Usage::

        app = web.Application(middlewares=[
            WebAppMiddleware(bot_token=BOT_TOKEN, max_age=3600),
        ])
    """

    proxies = parse_trusted_proxies(trusted_proxies)
    warned_about_proxy = False

    @web.middleware
    async def _middleware(request: web.Request, handler):
        nonlocal warned_about_proxy
        if request.method == "OPTIONS" or not request.path.startswith(api_prefix):
            return await handler(request)

        address = client_address(request, proxies) if fail_guard is not None else ""
        if fail_guard is not None:
            if not proxies and not warned_about_proxy and request.headers.get("X-Forwarded-For"):
                warned_about_proxy = True
                logger.warning(
                    "WebAppFailGuard is active behind a reverse proxy but trusted_proxies is not "
                    "set: all clients share the proxy address, so one offender bans everyone. "
                    "Pass trusted_proxies=[...] to WebAppMiddleware."
                )
            if fail_guard.is_banned(address):
                return web.json_response({"ok": False, "error": "Not Found"}, status=404)

        try:
            if sessions is not None:
                early = await _authorize_with_session(request)
                if early is not None:
                    return early
            else:
                request["webapp_init_data"] = await get_init_data(request, bot_token, max_age)
        except WebAppDataError as exc:
            if fail_guard is not None:
                fail_guard.record_failure(address)
            # The reason stays in the server log; the client gets a fixed text.
            logger.debug("WebApp auth rejected on %s: %s", request.path, exc)
            return _auth_error_response(exc)

        return await handler(request)

    session_root = api_prefix.rstrip("/") + "/session"

    async def _authorize_with_session(request: web.Request) -> Optional[web.Response]:
        """
        Authorise a request when sessions are enabled.

        Returns a ready response for the session endpoints, ``None`` when the
        request is authorised and should go on to its handler; raises
        WebAppDataError otherwise.
        """
        path = request.path.rstrip("/")
        if path == session_root or path.startswith(session_root + "/"):
            action = path[len(session_root):].lstrip("/")
            if request.method != "POST" or action not in ("", "refresh", "ticket", "close"):
                # Bare error = 404, the same answer as for any unknown route.
                raise WebAppDataError("no such session endpoint")
            return await _serve_session_endpoint(request, sessions, action)

        key = _session_key(request)
        if key:
            _attach_session(request, sessions, sessions.authenticate(key))
            return None

        # EventSource cannot send headers, so a stream is opened with a
        # single-use ticket. GET only: a ticket must not authorise a change.
        ticket = request.rel_url.query.get("ticket", "") if request.method == "GET" else ""
        if ticket:
            _attach_session(request, sessions, sessions.redeem_ticket(ticket))
            return None

        if allow_init_data:
            request["webapp_init_data"] = await get_init_data(request, bot_token, max_age)
            return None
        if _extract_raw(request) is not None:
            raise WebAppSessionRequiredError()  # an old page that still sends initData
        raise WebAppDataError("session key not found in request headers")

    return _middleware


@web.middleware
async def webapp_auth_middleware(request: web.Request, handler):
    """
    Bare aiohttp middleware that validates initData on every request.

    Reads bot token from ``app["bot_token"]``. Prefer :class:`WebAppMiddleware`
    for new code (accepts token directly in constructor).
    """
    bot_token: Optional[str] = request.app.get("bot_token")
    if not bot_token:
        logger.error("webapp_auth_middleware: app['bot_token'] is not set")
        return web.json_response({"ok": False, "error": "Server misconfiguration"}, status=500)

    if request.method == "OPTIONS" or request.path.startswith("/static"):
        return await handler(request)

    try:
        init_data = await get_init_data(request, bot_token)
    except WebAppDataError as exc:
        logger.debug("WebApp auth rejected on %s: %s", request.path, exc)
        return _auth_error_response(exc)

    request["webapp_init_data"] = init_data
    return await handler(request)
