"""
Short-lived WebApp sessions with automatic renewal.

Why this exists
---------------
``initData`` is a bearer credential: whoever holds the string acts as that
user until it expires. Checking it on every request forces a choice between
a long lifetime (a leaked string works for a day) and a short one (a mini-app
left open has to be reopened every hour). MAX offers no way to obtain a fresh
``initData`` without reopening the mini-app.

A session removes the choice:

1. The page presents ``initData`` **once**, right after it opens. The server
   accepts it only while it is fresh and only one time, and answers with its
   own random *session key* that lives for minutes.
2. While the page is open it swaps the key for a new one in the background.
   The replaced key stops working after a short grace period.
3. When the page is closed (or put to sleep) it stops renewing, and the last
   key dies by itself.

What a thief gets
-----------------
* a leaked ``initData``: nothing once the real page has opened its session,
  and nothing at all after ``init_data_max_age``;
* a leaked session key: access until the next renewal. If the thief renews
  it, the real page soon presents a key the server has already replaced; the
  server treats that as proof of a copy and closes the whole session.

Event streams never see the key: ``EventSource`` cannot send headers, so the
page asks for a single-use *ticket* (valid for seconds) and puts that into
the URL instead. Nothing reusable reaches an access log.

The manager has no dependency on a web framework. For aiohttp pass it to
``WebAppMiddleware(sessions=...)``; with any other server call ``open`` /
``refresh`` / ``authenticate`` from your own endpoints::

    sessions = WebAppSessionManager(bot_token=BOT_TOKEN)
    await sessions.start()

    grant = await sessions.open(raw_init_data)        # POST /api/session
    session = sessions.authenticate(key_from_header)  # every other request
    grant = await sessions.refresh(key_from_header)   # POST /api/session/refresh
"""

import hashlib
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple, Union

from aioscam.db import Database
from aioscam.webapp.init_data import (
    WebAppDataError,
    WebAppExpiredError,
    WebAppInitData,
    validate_init_data,
)

__all__ = [
    "WebAppSession",
    "WebAppSessionManager",
    "SessionGrant",
    "SessionTicket",
    "WebAppSessionError",
    "WebAppSessionExpiredError",
    "WebAppSessionRevokedError",
    "WebAppSessionRequiredError",
    "WebAppInitDataReusedError",
    "WebAppSessionLimitError",
]

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS webapp_sessions (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    user_id INTEGER,
    init_data TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    key_hash TEXT NOT NULL,
    key_expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS webapp_used_init_data (
    scope TEXT NOT NULL,
    signature TEXT NOT NULL,
    forget_at REAL NOT NULL,
    PRIMARY KEY (scope, signature)
);
"""

# Replaced keys remembered per session so that presenting one again can be
# recognised. Older ones are forgotten and then simply look unknown.
_REPLACED_KEYS_KEPT = 64
# Unredeemed stream tickets a single session may hold.
_TICKETS_PER_SESSION = 4
# Expired rows are cleared from memory and storage this often (seconds),
# piggy-backed on session opening — no background task to manage.
_PURGE_EVERY = 600


# ── Errors ───────────────────────────────────────────────────────────────────
# All of them extend WebAppDataError, so code that already handles a failed
# initData check (including WebAppMiddleware) handles these the same way:
# HTTP 401 with a fixed text and a stable ``code`` the page can act on.


class WebAppSessionError(WebAppDataError):
    """The presented session key or stream ticket is not known to the server."""

    code = "session_invalid"
    public_message = "session is not valid; reopen the mini-app"
    http_status = 401

    def __init__(self, message: str = "unknown session key", hint: str = "") -> None:
        super().__init__(
            message,
            hint or "the page should open a new session with its initData; if that fails, "
                    "the user has to reopen the mini-app",
        )


class WebAppSessionExpiredError(WebAppSessionError):
    """The key was not renewed in time, or the session reached its age limit."""

    code = "session_expired"
    public_message = "session expired; reopen the mini-app"

    def __init__(self) -> None:
        super().__init__("session expired")


class WebAppSessionRevokedError(WebAppSessionError):
    """
    A key that had already been replaced was presented for renewal.

    Two parties hold copies of the same key, so the whole session is closed:
    whichever of them is the intruder loses access together with the owner,
    and the owner is asked to reopen the mini-app.
    """

    code = "session_revoked"
    public_message = "session was closed; reopen the mini-app"

    def __init__(self) -> None:
        super().__init__("a replaced session key was presented again; session closed")


class WebAppSessionRequiredError(WebAppSessionError):
    """initData was sent to an endpoint that accepts only a session key."""

    code = "session_required"
    public_message = "open a session first"

    def __init__(self) -> None:
        super().__init__(
            "initData is accepted only when opening a session",
            hint="the page must POST its initData to <api_prefix>/session once and then send "
                 "'Authorization: MaxSession <key>'; update the page script, or pass "
                 "allow_init_data=True to WebAppMiddleware during the transition",
        )


class WebAppInitDataReusedError(WebAppDataError):
    """The same initData was presented a second time to open a session."""

    code = "init_data_used"
    public_message = "initData was already used; reopen the mini-app"
    http_status = 401

    def __init__(self) -> None:
        super().__init__(
            "initData was already exchanged for a session",
            hint="each mini-app launch may open one session; a second attempt is either a "
                 "page that lost its key (the user reopens the mini-app) or a replay",
        )


class WebAppSessionLimitError(WebAppDataError):
    """The server holds as many sessions as it is allowed to."""

    code = "busy"
    public_message = "too many sessions; try again later"
    http_status = 503

    def __init__(self) -> None:
        super().__init__("session limit reached", hint="raise max_sessions if this is real load")


# ── Value objects ────────────────────────────────────────────────────────────


class WebAppSession:
    """
    One opened mini-app as the server sees it.

    Attributes:
        id: Server-side identifier (never sent to the page).
        init_data: The validated initData the session was opened with.
        created_at: Unix time the session was opened.
        expires_at: Unix time after which it cannot be renewed any more.
        key_expires_at: Unix time the current key stops working unless the
            page renews it. Moves forward with every renewal.
    """

    __slots__ = ("id", "init_data", "created_at", "expires_at", "key_expires_at",
                 "_key_hash", "_replaced")

    def __init__(self, id: str, init_data: WebAppInitData, created_at: float,
                 expires_at: float, key_expires_at: float, key_hash: str) -> None:
        self.id = id
        self.init_data = init_data
        self.created_at = created_at
        self.expires_at = expires_at
        self.key_expires_at = key_expires_at
        self._key_hash = key_hash
        self._replaced: List[str] = []

    @property
    def user_id(self) -> Optional[int]:
        return self.init_data.user.id if self.init_data.user else None

    def __repr__(self) -> str:  # no key material, no personal data
        return f"WebAppSession(id={self.id[:8]}…, user_id={self.user_id})"


class SessionGrant:
    """
    What the page receives when a session is opened or renewed.

    Attributes:
        key: The session key. Shown exactly once — the server keeps only its
            SHA-256 digest.
        expires_in: Seconds the key is accepted for.
        refresh_in: Seconds after which the page should ask for the next key.
        session_expires_in: Seconds until the mini-app must be reopened
            regardless of renewals.
        session: The server-side session object.
    """

    __slots__ = ("key", "expires_in", "refresh_in", "session_expires_in", "session")

    def __init__(self, key: str, expires_in: int, refresh_in: int,
                 session_expires_in: int, session: WebAppSession) -> None:
        self.key = key
        self.expires_in = expires_in
        self.refresh_in = refresh_in
        self.session_expires_in = session_expires_in
        self.session = session

    def as_dict(self) -> Dict[str, object]:
        """JSON body for the page."""
        return {
            "ok": True,
            "key": self.key,
            "expires_in": self.expires_in,
            "refresh_in": self.refresh_in,
            "session_expires_in": self.session_expires_in,
        }

    def __repr__(self) -> str:
        return f"SessionGrant(expires_in={self.expires_in}, session={self.session!r})"


class SessionTicket:
    """A single-use pass for opening one event stream."""

    __slots__ = ("ticket", "expires_in")

    def __init__(self, ticket: str, expires_in: int) -> None:
        self.ticket = ticket
        self.expires_in = expires_in

    def as_dict(self) -> Dict[str, object]:
        return {"ok": True, "ticket": self.ticket, "expires_in": self.expires_in}


def _digest(secret: str) -> str:
    # Keys and tickets are 190+ bits of randomness, so a plain hash is enough:
    # there is nothing to brute-force, and the stored digest cannot be used
    # as a key.
    return hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest()


# ── Manager ──────────────────────────────────────────────────────────────────


class WebAppSessionManager:
    """
    Opens, renews and checks WebApp sessions.

    Args:
        bot_token: Bot token used to verify the initData signature.
        init_data_max_age: initData older than this (seconds) cannot open a
            session. It is used once, right after the mini-app opens, so
            minutes are enough; the default leaves room for a slow first load
            and for clocks that disagree a little.
        key_ttl: Lifetime of one session key in seconds. This is also how
            long a closed or sleeping page keeps its access, and how long a
            stolen key stays useful if nobody renews it. The page renews at
            half of this.
        session_ttl: Absolute age limit of a session in seconds; after it the
            mini-app has to be reopened however active it was.
        grace: Seconds a replaced key is still accepted. Covers requests that
            were already on their way and a renewal whose answer got lost.
            Default: 30, or a third of ``key_ttl`` when that is shorter.
        ticket_ttl: Lifetime of an event-stream ticket in seconds.
        max_sessions: Sessions held in total; beyond it ``open`` raises
            :class:`WebAppSessionLimitError` (HTTP 503).
        max_sessions_per_user: Sessions one user may hold; opening one more
            closes that user's oldest.
        db_path: Optional path of an SQLite file (for example
            ``".aioscam/bot.db"``, shared with ChatRegistry and PollManager).
            With it sessions survive a restart of the bot; without it every
            open mini-app has to be reopened after a restart. Only digests of
            keys are written, never the keys.
        clock: Time source returning Unix seconds (for tests).

    Call :meth:`start` before use and :meth:`close` on shutdown when
    ``db_path`` is set; without it both are optional.
    """

    def __init__(
        self,
        bot_token: str,
        *,
        init_data_max_age: int = 300,
        key_ttl: int = 900,
        session_ttl: int = 12 * 3600,
        grace: Optional[int] = None,
        ticket_ttl: int = 30,
        max_sessions: int = 10000,
        max_sessions_per_user: int = 8,
        db_path: Optional[Union[str, Path]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not bot_token:
            raise ValueError("bot_token is required")
        for name, value in (
            ("init_data_max_age", init_data_max_age), ("key_ttl", key_ttl),
            ("session_ttl", session_ttl), ("ticket_ttl", ticket_ttl),
            ("max_sessions", max_sessions), ("max_sessions_per_user", max_sessions_per_user),
        ):
            if value <= 0:
                # Zero would mean "never expires" — exactly what sessions exist to avoid.
                raise ValueError(f"{name} must be positive")
        if grace is None:
            grace = min(30, int(key_ttl) // 3)
        if grace < 0:
            raise ValueError("grace must not be negative")
        if grace >= key_ttl:
            raise ValueError("grace must be shorter than key_ttl")

        self._bot_token = bot_token
        self.init_data_max_age = int(init_data_max_age)
        self.key_ttl = int(key_ttl)
        self.session_ttl = int(session_ttl)
        self.grace = int(grace)
        self.ticket_ttl = int(ticket_ttl)
        self.max_sessions = int(max_sessions)
        self.max_sessions_per_user = int(max_sessions_per_user)
        self._clock = clock

        # Rows of several bots may share one database file; the scope keeps
        # them apart without storing the token itself.
        self._scope = hashlib.sha256(b"aioscam-webapp-session:" + bot_token.encode()).hexdigest()[:16]

        self._sessions: Dict[str, WebAppSession] = {}
        # key digest -> (session id, accepted_until). ``None`` marks the
        # session's current key (its validity is session.key_expires_at); a
        # number marks a replaced key, accepted until that moment only.
        self._keys: Dict[str, Tuple[str, Optional[float]]] = {}
        self._by_user: Dict[Optional[int], List[str]] = {}
        # initData signature -> moment it may be forgotten (it is too old to
        # be accepted by then anyway).
        self._used: Dict[str, float] = {}
        # ticket digest -> (session id, expires_at)
        self._tickets: Dict[str, Tuple[str, float]] = {}

        self._db: Optional[Database] = Database.open(db_path) if db_path is not None else None
        self._db_path = db_path
        self._started = False
        self._last_purge = clock()

    # ── lifecycle ────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Load sessions saved by a previous run (no-op without ``db_path``)."""
        if self._started:
            return
        self._started = True
        if self._db_path is None:
            return
        if self._db is None:  # reopened after close()
            self._db = Database.open(self._db_path)
        try:
            await self._db.executescript(_SCHEMA)
            now = self._clock()
            rows = await self._db.execute(
                "SELECT id, init_data, created_at, expires_at, key_hash, key_expires_at "
                "FROM webapp_sessions WHERE scope=? AND expires_at>? AND key_expires_at>?",
                (self._scope, now, now),
            )
            for row in rows:
                try:
                    init_data = WebAppInitData(**json.loads(row["init_data"]))
                except (ValueError, TypeError):
                    continue  # a row we cannot read is a session we do not restore
                session = WebAppSession(
                    row["id"], init_data, row["created_at"], row["expires_at"],
                    row["key_expires_at"], row["key_hash"],
                )
                self._register(session)
            used = await self._db.execute(
                "SELECT signature, forget_at FROM webapp_used_init_data WHERE scope=? AND forget_at>?",
                (self._scope, now),
            )
            for row in used:
                self._used[row["signature"]] = row["forget_at"]
            if rows:
                logger.info("WebApp sessions restored: %d", len(self._sessions))
        except Exception as exc:
            # Sessions still work from memory; they just will not outlive a restart.
            logger.warning("WebApp session storage is unavailable (%s); keeping sessions in memory only",
                           type(exc).__name__)
            db, self._db = self._db, None
            try:
                await db.close()
            except Exception:
                pass

    async def close(self) -> None:
        """Release the database (sessions stay saved for the next run)."""
        if self._db is not None:
            db, self._db = self._db, None
            await db.close()
        self._started = False

    # ── opening and renewing ─────────────────────────────────────────────

    async def open(self, init_data_raw: str) -> SessionGrant:
        """
        Exchange fresh initData for a session.

        Raises:
            WebAppDataError: initData is missing, malformed, wrongly signed or
                older than ``init_data_max_age`` (the usual subclasses).
            WebAppInitDataReusedError: this initData already opened a session.
            WebAppSessionLimitError: the server is at ``max_sessions``.
        """
        if not init_data_raw:
            raise WebAppDataError("initData not found in request headers or body")
        await self._ensure_started()
        # Signature first, age second — and the age by this manager's clock, so
        # that every deadline here is measured by one time source.
        init_data = validate_init_data(init_data_raw, self._bot_token, max_age=0)
        now = self._clock()
        age = int(now - init_data.auth_date)
        if age > self.init_data_max_age:
            raise WebAppExpiredError(age_seconds=age, max_age=self.init_data_max_age)
        if now - self._last_purge > _PURGE_EVERY:
            await self.purge()

        # The signature covers the sorted, decoded parameters, so it identifies
        # the initData whatever order or encoding the raw string arrives in —
        # a digest of the raw string could be dodged by reordering parameters.
        signature = _digest(init_data.hash)
        self._forget_old_marks(now)
        if signature in self._used:
            raise WebAppInitDataReusedError()

        if len(self._sessions) >= self.max_sessions:
            self._sweep(now)
            if len(self._sessions) >= self.max_sessions:
                raise WebAppSessionLimitError()

        # Marked before the first await: two simultaneous requests carrying the
        # same initData must not both get a session.
        forget_at = init_data.auth_date + self.init_data_max_age + 60
        self._used[signature] = forget_at

        user_id = init_data.user.id if init_data.user else None
        evicted = []
        owned = self._by_user.get(user_id, [])
        while len(owned) >= self.max_sessions_per_user:
            oldest = self._sessions.get(owned[0])
            if oldest is None:
                owned.pop(0)
                continue
            self._unregister(oldest)
            evicted.append(oldest.id)

        key = secrets.token_urlsafe(32)
        expires_at = now + self.session_ttl
        session = WebAppSession(
            secrets.token_hex(16), init_data, now, expires_at,
            min(now + self.key_ttl, expires_at), _digest(key),
        )
        self._register(session)

        await self._store_used(signature, forget_at)
        await self._store_session(session)
        for session_id in evicted:
            await self._delete_stored(session_id)
        logger.debug("WebApp session opened user=%s", user_id)
        return self._grant(key, session, now)

    async def refresh(self, key: str) -> SessionGrant:
        """
        Replace a session key with a new one.

        The presented key keeps working for ``grace`` seconds, then becomes
        void. Presenting a void key here closes the session.

        Raises:
            WebAppSessionError: the key is unknown.
            WebAppSessionExpiredError: the key or the session ran out.
            WebAppSessionRevokedError: the key had already been replaced.
        """
        await self._ensure_started()
        now = self._clock()
        key_hash = _digest(key or "")
        session, accepted_until = self._lookup(key_hash)

        if accepted_until is not None and now > accepted_until:
            # The owner's page always holds the newest key. A request with an
            # older one means a second copy exists somewhere.
            logger.warning("WebApp session closed: a replaced key was presented again (user=%s)",
                           session.user_id)
            self._unregister(session)
            await self._delete_stored(session.id)
            raise WebAppSessionRevokedError()

        if now >= session.key_expires_at or now >= session.expires_at:
            self._unregister(session)
            await self._delete_stored(session.id)
            raise WebAppSessionExpiredError()

        new_key = secrets.token_urlsafe(32)
        previous = session._key_hash
        self._keys[previous] = (session.id, min(now + self.grace, session.key_expires_at))
        session._replaced.append(previous)
        while len(session._replaced) > _REPLACED_KEYS_KEPT:
            self._keys.pop(session._replaced.pop(0), None)

        session._key_hash = _digest(new_key)
        self._keys[session._key_hash] = (session.id, None)
        session.key_expires_at = min(now + self.key_ttl, session.expires_at)
        await self._store_session(session)
        return self._grant(new_key, session, now)

    # ── checking ─────────────────────────────────────────────────────────

    def authenticate(self, key: str) -> WebAppSession:
        """
        Return the session a key belongs to.

        Raises:
            WebAppSessionError: unknown key, or a replaced key past its grace.
            WebAppSessionExpiredError: the key or the session ran out.
        """
        now = self._clock()
        session, accepted_until = self._lookup(_digest(key or ""))
        if accepted_until is not None:
            if now > accepted_until:
                # Not an alarm by itself (a request can simply be late); the
                # alarm is raised when such a key is presented for renewal.
                raise WebAppSessionError("replaced session key")
            return session
        if now >= session.key_expires_at or now >= session.expires_at:
            self._unregister(session)  # the stored row is removed by purge()/start()
            raise WebAppSessionExpiredError()
        return session

    def is_alive(self, session: WebAppSession) -> bool:
        """True while the session exists and its current key has not run out."""
        now = self._clock()
        return (
            self._sessions.get(session.id) is session
            and now < session.key_expires_at
            and now < session.expires_at
        )

    # ── event-stream tickets ─────────────────────────────────────────────

    def issue_ticket(self, session: WebAppSession) -> SessionTicket:
        """
        Create a single-use pass for one event stream of this session.

        ``EventSource`` can only put credentials into the URL, and URLs end up
        in access logs. A ticket is worthless there: it works once and only
        for a few seconds.
        """
        if not self.is_alive(session):
            raise WebAppSessionExpiredError()
        now = self._clock()
        mine = [digest for digest, (sid, _) in self._tickets.items() if sid == session.id]
        for digest in mine[: max(0, len(mine) - _TICKETS_PER_SESSION + 1)]:
            self._tickets.pop(digest, None)
        if len(self._tickets) > 4 * self.max_sessions:
            for digest in [d for d, (_, exp) in self._tickets.items() if exp <= now]:
                self._tickets.pop(digest, None)
        ticket = secrets.token_urlsafe(24)
        self._tickets[_digest(ticket)] = (session.id, now + self.ticket_ttl)
        return SessionTicket(ticket, self.ticket_ttl)

    def redeem_ticket(self, ticket: str) -> WebAppSession:
        """Spend a ticket and return its session. A ticket works once."""
        entry = self._tickets.pop(_digest(ticket or ""), None)
        if entry is None:
            raise WebAppSessionError("unknown or already used stream ticket")
        session_id, expires_at = entry
        session = self._sessions.get(session_id)
        if session is None:
            raise WebAppSessionError("stream ticket of a closed session")
        if self._clock() > expires_at or not self.is_alive(session):
            raise WebAppSessionExpiredError()
        return session

    # ── closing ──────────────────────────────────────────────────────────

    async def revoke(self, session: WebAppSession) -> bool:
        """Close one session now. Returns False if it was already gone."""
        if self._sessions.get(session.id) is not session:
            return False
        self._unregister(session)
        await self._delete_stored(session.id)
        return True

    async def revoke_user(self, user_id: int) -> int:
        """
        Close every session of a user — call it when the user is blocked or
        dismissed so that an open mini-app loses access immediately.
        """
        closed = 0
        for session_id in list(self._by_user.get(user_id, [])):
            session = self._sessions.get(session_id)
            if session is not None and await self.revoke(session):
                closed += 1
        return closed

    async def purge(self) -> int:
        """Drop expired sessions from memory and storage; returns how many."""
        now = self._clock()
        self._last_purge = now
        removed = self._sweep(now)
        self._forget_old_marks(now)
        if self._db is not None:
            try:
                await self._db.execute(
                    "DELETE FROM webapp_sessions WHERE scope=? AND (expires_at<=? OR key_expires_at<=?)",
                    (self._scope, now, now),
                )
                await self._db.execute(
                    "DELETE FROM webapp_used_init_data WHERE scope=? AND forget_at<=?",
                    (self._scope, now),
                )
            except Exception as exc:
                logger.warning("WebApp session cleanup failed (%s)", type(exc).__name__)
        return removed

    def session_count(self, user_id: Optional[int] = None) -> int:
        """Sessions held now (all, or one user's)."""
        if user_id is not None:
            return len(self._by_user.get(user_id, []))
        return len(self._sessions)

    # ── internals ────────────────────────────────────────────────────────

    async def _ensure_started(self) -> None:
        if not self._started:
            await self.start()

    def _grant(self, key: str, session: WebAppSession, now: float) -> SessionGrant:
        expires_in = max(1, int(session.key_expires_at - now))
        return SessionGrant(
            key=key,
            expires_in=expires_in,
            # Half-way leaves a full half of the key's life for retries.
            refresh_in=max(1, expires_in // 2),
            session_expires_in=max(1, int(session.expires_at - now)),
            session=session,
        )

    def _lookup(self, key_hash: str) -> Tuple[WebAppSession, Optional[float]]:
        entry = self._keys.get(key_hash)
        if entry is None:
            raise WebAppSessionError()
        session = self._sessions.get(entry[0])
        if session is None:
            self._keys.pop(key_hash, None)
            raise WebAppSessionError()
        return session, entry[1]

    def _register(self, session: WebAppSession) -> None:
        self._sessions[session.id] = session
        self._keys[session._key_hash] = (session.id, None)
        self._by_user.setdefault(session.user_id, []).append(session.id)

    def _unregister(self, session: WebAppSession) -> None:
        self._sessions.pop(session.id, None)
        self._keys.pop(session._key_hash, None)
        for digest in session._replaced:
            self._keys.pop(digest, None)
        session._replaced.clear()
        owned = self._by_user.get(session.user_id)
        if owned is not None:
            try:
                owned.remove(session.id)
            except ValueError:
                pass
            if not owned:
                self._by_user.pop(session.user_id, None)
        for digest in [d for d, (sid, _) in self._tickets.items() if sid == session.id]:
            self._tickets.pop(digest, None)

    def _sweep(self, now: float) -> int:
        expired = [s for s in self._sessions.values()
                   if now >= s.key_expires_at or now >= s.expires_at]
        for session in expired:
            self._unregister(session)
        return len(expired)

    def _forget_old_marks(self, now: float) -> None:
        if len(self._used) < 1024:
            return  # cheap enough to keep; sweep only when it has grown
        for signature in [s for s, forget_at in self._used.items() if forget_at <= now]:
            self._used.pop(signature, None)

    async def _store_session(self, session: WebAppSession) -> None:
        if self._db is None:
            return
        # The initData signature is of no use to handlers and is not written:
        # a database copy must not help anyone rebuild a presentable string.
        stored = session.init_data.model_dump()
        stored["hash"] = ""
        try:
            await self._db.execute(
                "INSERT INTO webapp_sessions "
                "(id, scope, user_id, init_data, created_at, expires_at, key_hash, key_expires_at) "
                "VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET key_hash=excluded.key_hash, "
                "key_expires_at=excluded.key_expires_at",
                (session.id, self._scope, session.user_id, json.dumps(stored, ensure_ascii=False),
                 session.created_at, session.expires_at, session._key_hash, session.key_expires_at),
            )
        except Exception as exc:
            logger.warning("WebApp session was not saved (%s); it will not survive a restart",
                           type(exc).__name__)

    async def _store_used(self, signature: str, forget_at: float) -> None:
        if self._db is None:
            return
        try:
            await self._db.execute(
                "INSERT OR REPLACE INTO webapp_used_init_data (scope, signature, forget_at) VALUES (?,?,?)",
                (self._scope, signature, forget_at),
            )
        except Exception as exc:
            logger.warning("WebApp initData mark was not saved (%s)", type(exc).__name__)

    async def _delete_stored(self, session_id: str) -> None:
        if self._db is None:
            return
        try:
            await self._db.execute("DELETE FROM webapp_sessions WHERE id=?", (session_id,))
        except Exception as exc:
            logger.warning("WebApp session was not removed from storage (%s)", type(exc).__name__)
