"""
WebApp sessions (aioscam.webapp.session) and event streams that end with
their authorisation.

Each class states the property it protects. The scenarios are the ones from
the threat model in the module docstring: a leaked initData, a leaked session
key, a stream that outlives its credential, a restart of the bot.
"""

import asyncio
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl, urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from aioscam.webapp import (
    EventStreamManager,
    WebAppDataError,
    WebAppExpiredError,
    WebAppInitDataReusedError,
    WebAppSessionError,
    WebAppSessionExpiredError,
    WebAppSessionLimitError,
    WebAppSessionManager,
    WebAppSessionRevokedError,
    WebAppSignatureError,
)
from aioscam.webapp.aiohttp import WebAppFailGuard, WebAppMiddleware, get_init_data

BOT_TOKEN = "test_bot_token_123"


class Clock:
    """Time the test moves by hand."""

    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_init_data(user_id: int = 1, auth_date=None, bot_token: str = BOT_TOKEN, **extra) -> str:
    params = {
        "auth_date": str(int(time.time() if auth_date is None else auth_date)),
        "query_id": f"q{user_id}",
        "user": json.dumps({"id": user_id, "first_name": "Тест"}, ensure_ascii=False),
        **extra,
    }
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode({**params, "hash": signature})


def manager(clock: Clock, **options) -> WebAppSessionManager:
    return WebAppSessionManager(BOT_TOKEN, clock=clock, **options)


def fresh(clock: Clock, user_id: int = 1, age: int = 0) -> str:
    return make_init_data(user_id, auth_date=clock.now - age)


# ── opening ──────────────────────────────────────────────────────────────────


class TestOpeningASession:
    """initData opens a session only while fresh, only once, only if genuine."""

    async def test_fresh_init_data_opens_a_session(self):
        clock = Clock()
        sessions = manager(clock)
        grant = await sessions.open(fresh(clock, user_id=42))

        assert grant.session.user_id == 42
        assert grant.expires_in == 900 and grant.refresh_in == 450
        assert grant.session_expires_in == 12 * 3600
        assert sessions.authenticate(grant.key) is grant.session
        assert set(grant.as_dict()) == {"ok", "key", "expires_in", "refresh_in", "session_expires_in"}

    async def test_same_init_data_cannot_open_a_second_session(self):
        clock = Clock()
        sessions = manager(clock)
        raw = fresh(clock)
        await sessions.open(raw)
        with pytest.raises(WebAppInitDataReusedError) as error:
            await sessions.open(raw)
        assert error.value.code == "init_data_used"

    async def test_reordered_or_reencoded_copy_is_still_the_same_init_data(self):
        """A replay must not get through by shuffling the query string."""
        clock = Clock()
        sessions = manager(clock)
        raw = fresh(clock)
        await sessions.open(raw)
        shuffled = urlencode(list(reversed(parse_qsl(raw, keep_blank_values=True))))
        assert shuffled != raw
        with pytest.raises(WebAppInitDataReusedError):
            await sessions.open(shuffled)

    async def test_simultaneous_requests_with_one_init_data_get_one_session(self):
        clock = Clock()
        sessions = manager(clock)
        raw = fresh(clock)
        results = await asyncio.gather(*(sessions.open(raw) for _ in range(5)), return_exceptions=True)
        opened = [r for r in results if not isinstance(r, Exception)]
        assert len(opened) == 1
        assert all(isinstance(r, WebAppInitDataReusedError) for r in results if isinstance(r, Exception))

    async def test_old_init_data_is_refused(self):
        clock = Clock()
        sessions = manager(clock, init_data_max_age=300)
        with pytest.raises(WebAppExpiredError) as error:
            await sessions.open(fresh(clock, age=301))
        assert error.value.code == "expired"
        await sessions.open(fresh(clock, user_id=2, age=299))  # just inside the window

    async def test_forged_init_data_is_refused(self):
        clock = Clock()
        sessions = manager(clock)
        with pytest.raises(WebAppSignatureError):
            await sessions.open(make_init_data(1, auth_date=clock.now, bot_token="another-token"))

    async def test_missing_init_data_is_the_bare_error(self):
        """Bare WebAppDataError = "nothing was sent" = 404 in the middleware."""
        sessions = manager(Clock())
        with pytest.raises(WebAppDataError) as error:
            await sessions.open("")
        assert type(error.value) is WebAppDataError

    async def test_a_failed_attempt_does_not_burn_the_init_data(self):
        """Only a successful exchange marks initData as used."""
        clock = Clock()
        # A long initData window so that the second attempt is still fresh.
        sessions = manager(clock, max_sessions=1, init_data_max_age=3600)
        await sessions.open(fresh(clock, user_id=1))
        raw = fresh(clock, user_id=2)
        with pytest.raises(WebAppSessionLimitError):
            await sessions.open(raw)
        clock.advance(901)  # the first session runs out and frees the slot
        assert (await sessions.open(raw)).session.user_id == 2


# ── renewing ─────────────────────────────────────────────────────────────────


class TestRenewal:
    """A key is replaced; the old one dies; a replayed old key closes the session."""

    async def test_renewal_issues_a_new_key_and_extends_the_session(self):
        clock = Clock()
        sessions = manager(clock)
        first = await sessions.open(fresh(clock))
        clock.advance(450)
        second = await sessions.refresh(first.key)

        assert second.key != first.key
        assert second.session is first.session
        clock.advance(600)  # 1050 s after opening: the first key would be dead
        assert sessions.authenticate(second.key) is first.session

    async def test_replaced_key_works_during_grace_then_stops(self):
        clock = Clock()
        sessions = manager(clock, grace=30)
        first = await sessions.open(fresh(clock))
        await sessions.refresh(first.key)

        clock.advance(29)
        assert sessions.authenticate(first.key)  # a request already on its way
        clock.advance(2)
        with pytest.raises(WebAppSessionError) as error:
            sessions.authenticate(first.key)
        assert error.value.code == "session_invalid"

    async def test_lost_answer_can_be_recovered_within_grace(self):
        """The page never received the new key and asks again with the old one."""
        clock = Clock()
        sessions = manager(clock, grace=30)
        first = await sessions.open(fresh(clock))
        await sessions.refresh(first.key)  # answer lost on the way
        clock.advance(10)
        again = await sessions.refresh(first.key)
        assert sessions.authenticate(again.key) is first.session

    async def test_replayed_old_key_closes_the_whole_session(self):
        """
        Thief and owner hold the same key. Whoever renews second presents a
        key the server has already replaced — the session ends for both.
        """
        clock = Clock()
        sessions = manager(clock, grace=30)
        stolen = await sessions.open(fresh(clock))
        thief = await sessions.refresh(stolen.key)  # the thief renews first
        clock.advance(31)

        with pytest.raises(WebAppSessionRevokedError) as error:
            await sessions.refresh(stolen.key)  # the owner's page comes next
        assert error.value.code == "session_revoked"

        with pytest.raises(WebAppSessionError):
            sessions.authenticate(thief.key)  # the thief's newer key is dead too
        with pytest.raises(WebAppSessionError):
            await sessions.refresh(thief.key)
        assert sessions.session_count() == 0

    async def test_unrenewed_key_expires_and_cannot_be_renewed_afterwards(self):
        """This is what ends a session whose page was closed or fell asleep."""
        clock = Clock()
        sessions = manager(clock, key_ttl=900)
        grant = await sessions.open(fresh(clock))
        clock.advance(900)
        with pytest.raises(WebAppSessionExpiredError):
            sessions.authenticate(grant.key)
        with pytest.raises(WebAppSessionError):
            await sessions.refresh(grant.key)

    async def test_session_cannot_be_renewed_past_its_age_limit(self):
        clock = Clock()
        sessions = manager(clock, key_ttl=900, session_ttl=3600)
        grant = await sessions.open(fresh(clock))
        for _ in range(7):  # 7 × 500 s = 3500 s of diligent renewing
            clock.advance(500)
            grant = await sessions.refresh(grant.key)
        assert grant.expires_in == 100  # the last key is cut to the limit
        clock.advance(100)
        with pytest.raises(WebAppSessionExpiredError):
            await sessions.refresh(grant.key)

    async def test_unknown_key_is_rejected_without_side_effects(self):
        clock = Clock()
        sessions = manager(clock)
        grant = await sessions.open(fresh(clock))
        for bad in ("", "x", grant.key + "x"):
            with pytest.raises(WebAppSessionError):
                sessions.authenticate(bad)
            with pytest.raises(WebAppSessionError):
                await sessions.refresh(bad)
        assert sessions.authenticate(grant.key)

    async def test_memory_for_replaced_keys_is_bounded(self):
        """A page renewing in a tight loop must not grow the server's memory."""
        clock = Clock()
        sessions = manager(clock)
        grant = await sessions.open(fresh(clock))
        for _ in range(500):
            grant = await sessions.refresh(grant.key)
        assert len(sessions._keys) <= 66  # current + at most 64 replaced (+1 slack)


# ── limits, revocation ───────────────────────────────────────────────────────


class TestLimitsAndRevocation:
    async def test_one_user_holds_a_limited_number_of_sessions(self):
        clock = Clock()
        sessions = manager(clock, max_sessions_per_user=2)
        first = await sessions.open(make_init_data(7, auth_date=clock.now, n="1"))
        second = await sessions.open(make_init_data(7, auth_date=clock.now, n="2"))
        third = await sessions.open(make_init_data(7, auth_date=clock.now, n="3"))

        assert sessions.session_count(7) == 2
        with pytest.raises(WebAppSessionError):
            sessions.authenticate(first.key)  # the oldest was closed
        assert sessions.authenticate(second.key) and sessions.authenticate(third.key)

    async def test_total_limit_refuses_new_sessions_with_503(self):
        clock = Clock()
        sessions = manager(clock, max_sessions=2)
        await sessions.open(fresh(clock, 1))
        await sessions.open(fresh(clock, 2))
        with pytest.raises(WebAppSessionLimitError) as error:
            await sessions.open(fresh(clock, 3))
        assert error.value.http_status == 503

    async def test_revoke_user_closes_every_session_of_that_user_only(self):
        """For "employee blocked": an open mini-app loses access at once."""
        clock = Clock()
        sessions = manager(clock)
        a1 = await sessions.open(make_init_data(1, auth_date=clock.now, n="1"))
        a2 = await sessions.open(make_init_data(1, auth_date=clock.now, n="2"))
        b = await sessions.open(fresh(clock, 2))

        assert await sessions.revoke_user(1) == 2
        for grant in (a1, a2):
            with pytest.raises(WebAppSessionError):
                sessions.authenticate(grant.key)
            assert not sessions.is_alive(grant.session)
        assert sessions.authenticate(b.key)

    async def test_configuration_that_would_disable_expiry_is_refused(self):
        for bad in ({"key_ttl": 0}, {"session_ttl": 0}, {"init_data_max_age": 0},
                    {"grace": 900, "key_ttl": 900}, {"grace": -1}):
            with pytest.raises(ValueError):
                WebAppSessionManager(BOT_TOKEN, **bad)
        with pytest.raises(ValueError):
            WebAppSessionManager("")

    async def test_default_grace_follows_a_short_key_lifetime(self):
        assert WebAppSessionManager(BOT_TOKEN).grace == 30
        assert WebAppSessionManager(BOT_TOKEN, key_ttl=60).grace == 20
        assert WebAppSessionManager(BOT_TOKEN, key_ttl=9).grace == 3

    async def test_nothing_secret_in_repr(self):
        clock = Clock()
        sessions = manager(clock)
        grant = await sessions.open(fresh(clock))
        text = repr(grant) + repr(grant.session)
        assert grant.key not in text and "Тест" not in text


# ── stream tickets ───────────────────────────────────────────────────────────


class TestStreamTickets:
    """What goes into an EventSource URL works once and for seconds."""

    async def test_ticket_works_exactly_once(self):
        clock = Clock()
        sessions = manager(clock)
        grant = await sessions.open(fresh(clock))
        ticket = sessions.issue_ticket(grant.session)
        assert sessions.redeem_ticket(ticket.ticket) is grant.session
        with pytest.raises(WebAppSessionError):
            sessions.redeem_ticket(ticket.ticket)

    async def test_ticket_expires_in_seconds(self):
        clock = Clock()
        sessions = manager(clock, ticket_ttl=30)
        grant = await sessions.open(fresh(clock))
        ticket = sessions.issue_ticket(grant.session)
        clock.advance(31)
        with pytest.raises(WebAppSessionExpiredError):
            sessions.redeem_ticket(ticket.ticket)

    async def test_ticket_is_not_a_session_key_and_vice_versa(self):
        clock = Clock()
        sessions = manager(clock)
        grant = await sessions.open(fresh(clock))
        ticket = sessions.issue_ticket(grant.session)
        with pytest.raises(WebAppSessionError):
            sessions.authenticate(ticket.ticket)
        with pytest.raises(WebAppSessionError):
            sessions.redeem_ticket(grant.key)

    async def test_ticket_of_a_closed_session_is_void(self):
        clock = Clock()
        sessions = manager(clock)
        grant = await sessions.open(fresh(clock))
        ticket = sessions.issue_ticket(grant.session)
        await sessions.revoke(grant.session)
        with pytest.raises(WebAppSessionError):
            sessions.redeem_ticket(ticket.ticket)
        with pytest.raises(WebAppSessionExpiredError):
            sessions.issue_ticket(grant.session)

    async def test_outstanding_tickets_per_session_are_bounded(self):
        clock = Clock()
        sessions = manager(clock)
        grant = await sessions.open(fresh(clock))
        tickets = [sessions.issue_ticket(grant.session).ticket for _ in range(20)]
        assert len(sessions._tickets) <= 4
        assert sessions.redeem_ticket(tickets[-1]) is grant.session  # the newest still works


# ── persistence ──────────────────────────────────────────────────────────────


class TestSurvivingARestart:
    """With db_path an open mini-app keeps working after the bot restarts."""

    async def test_session_and_used_marks_survive(self, tmp_path):
        clock = Clock()
        path = tmp_path / "bot.db"
        before = manager(clock, db_path=path)
        await before.start()
        raw = fresh(clock, user_id=5)
        grant = await before.open(raw)
        grant = await before.refresh(grant.key)
        await before.close()

        after = manager(clock, db_path=path)
        await after.start()
        try:
            session = after.authenticate(grant.key)
            assert session.user_id == 5
            assert session.init_data.user.first_name == "Тест"
            with pytest.raises(WebAppInitDataReusedError):
                await after.open(raw)  # the replay mark was restored as well
            assert (await after.refresh(grant.key)).key != grant.key
        finally:
            await after.close()

    async def test_neither_keys_nor_the_init_data_signature_are_written(self, tmp_path):
        clock = Clock()
        path = tmp_path / "bot.db"
        sessions = manager(clock, db_path=path)
        await sessions.start()
        raw = fresh(clock)
        grant = await sessions.open(raw)
        signature = dict(parse_qsl(raw))["hash"]
        await sessions.close()

        content = path.read_bytes()
        assert grant.key.encode() not in content
        assert signature.encode() not in content

    async def test_expired_sessions_are_not_restored(self, tmp_path):
        clock = Clock()
        path = tmp_path / "bot.db"
        before = manager(clock, db_path=path)
        await before.start()
        grant = await before.open(fresh(clock))
        await before.close()

        clock.advance(901)
        after = manager(clock, db_path=path)
        await after.start()
        try:
            assert after.session_count() == 0
            with pytest.raises(WebAppSessionError):
                after.authenticate(grant.key)
        finally:
            await after.close()

    async def test_another_bots_sessions_in_the_same_file_are_ignored(self, tmp_path):
        clock = Clock()
        path = tmp_path / "bot.db"
        first = WebAppSessionManager("token-of-bot-one", clock=clock, db_path=path)
        await first.start()
        grant = await first.open(make_init_data(1, auth_date=clock.now, bot_token="token-of-bot-one"))
        await first.close()

        second = WebAppSessionManager("token-of-bot-two", clock=clock, db_path=path)
        await second.start()
        try:
            with pytest.raises(WebAppSessionError):
                second.authenticate(grant.key)
        finally:
            await second.close()

    async def test_purge_removes_expired_rows(self, tmp_path):
        clock = Clock()
        path = tmp_path / "bot.db"
        sessions = manager(clock, db_path=path)
        await sessions.start()
        try:
            await sessions.open(fresh(clock, 1))
            await sessions.open(fresh(clock, 2))
            clock.advance(901)
            assert await sessions.purge() == 2
            assert sessions.session_count() == 0
        finally:
            await sessions.close()
        assert self._stored_rows(path) == 0

    async def test_housekeeping_runs_by_itself_when_sessions_are_opened(self, tmp_path):
        """No background task and no cron: stale rows must still not pile up."""
        clock = Clock()
        path = tmp_path / "bot.db"
        sessions = manager(clock, db_path=path)
        await sessions.start()
        try:
            await sessions.open(fresh(clock, 1))
            clock.advance(901)
            keeper = await sessions.open(fresh(clock, 2))
            assert sessions.session_count() == 1
            assert sessions.authenticate(keeper.key)
        finally:
            await sessions.close()
        assert self._stored_rows(path) == 1

    @staticmethod
    def _stored_rows(path) -> int:
        import sqlite3

        with sqlite3.connect(str(path)) as conn:
            return conn.execute("SELECT COUNT(*) FROM webapp_sessions").fetchone()[0]

    async def test_unusable_storage_degrades_to_memory(self, tmp_path):
        clock = Clock()
        sessions = manager(clock, db_path=tmp_path)  # a directory, not a file
        await sessions.start()
        grant = await sessions.open(fresh(clock))
        assert sessions.authenticate(grant.key)


# ── aiohttp middleware ───────────────────────────────────────────────────────


async def _whoami(request: web.Request) -> web.Response:
    return web.json_response({
        "user_id": request["webapp_init_data"].user.id,
        "has_session": "webapp_session" in request,
    })


def _app(sessions=None, **middleware_options) -> web.Application:
    app = web.Application(middlewares=[
        WebAppMiddleware(bot_token=BOT_TOKEN, sessions=sessions, **middleware_options),
    ])
    app.router.add_get("/api/me", _whoami)
    app.router.add_post("/api/act", _whoami)
    return app


def _auth(key: str) -> dict:
    return {"Authorization": f"MaxSession {key}"}


class TestMiddlewareWithSessions:
    async def test_full_cycle_open_use_renew_close(self):
        sessions = WebAppSessionManager(BOT_TOKEN)
        async with TestClient(TestServer(_app(sessions))) as client:
            opened = await client.post("/api/session", headers={"Authorization": f"MaxWebApp {make_init_data(9)}"})
            assert opened.status == 200
            assert opened.headers["Cache-Control"] == "no-store"
            key = (await opened.json())["key"]

            me = await client.get("/api/me", headers=_auth(key))
            assert await me.json() == {"user_id": 9, "has_session": True}

            renewed = await client.post("/api/session/refresh", headers=_auth(key))
            new_key = (await renewed.json())["key"]
            assert new_key != key
            assert (await client.get("/api/me", headers=_auth(new_key))).status == 200

            closed = await client.post("/api/session/close", headers=_auth(new_key))
            assert closed.status == 200
            gone = await client.get("/api/me", headers=_auth(new_key))
            assert gone.status == 401 and (await gone.json())["code"] == "session_invalid"
            # closing twice is not an error
            assert (await client.post("/api/session/close", headers=_auth(new_key))).status == 200

    async def test_init_data_in_the_json_body_also_opens_a_session(self):
        sessions = WebAppSessionManager(BOT_TOKEN)
        async with TestClient(TestServer(_app(sessions))) as client:
            opened = await client.post("/api/session", json={"initData": make_init_data(3)})
            assert opened.status == 200

    async def test_init_data_in_the_url_does_not_open_a_session(self):
        """The URL is what leaks into access logs — it must not be accepted there."""
        sessions = WebAppSessionManager(BOT_TOKEN)
        async with TestClient(TestServer(_app(sessions))) as client:
            resp = await client.post("/api/session", params={"initData": make_init_data(3)})
            assert resp.status == 404
            assert sessions.session_count() == 0

    async def test_raw_init_data_no_longer_works_on_ordinary_routes(self):
        """Otherwise a stolen string would simply bypass the sessions."""
        sessions = WebAppSessionManager(BOT_TOKEN)
        async with TestClient(TestServer(_app(sessions))) as client:
            raw = make_init_data(4)
            for kwargs in ({"headers": {"Authorization": f"MaxWebApp {raw}"}}, {"params": {"initData": raw}}):
                resp = await client.get("/api/me", **kwargs)
                assert resp.status == 401
                assert (await resp.json())["code"] == "session_required"

    async def test_transition_mode_accepts_both(self):
        sessions = WebAppSessionManager(BOT_TOKEN)
        async with TestClient(TestServer(_app(sessions, allow_init_data=True))) as client:
            old_page = await client.get("/api/me", headers={"Authorization": f"MaxWebApp {make_init_data(4)}"})
            assert await old_page.json() == {"user_id": 4, "has_session": False}
            key = (await (await client.post(
                "/api/session", headers={"Authorization": f"MaxWebApp {make_init_data(5)}"})).json())["key"]
            new_page = await client.get("/api/me", headers=_auth(key))
            assert await new_page.json() == {"user_id": 5, "has_session": True}

    async def test_nothing_sent_looks_like_an_unknown_route(self):
        sessions = WebAppSessionManager(BOT_TOKEN)
        async with TestClient(TestServer(_app(sessions))) as client:
            assert (await client.get("/api/me")).status == 404
            assert (await client.post("/api/session")).status == 404
            assert (await client.post("/api/session/refresh")).status == 404
            assert (await client.get("/api/session")).status == 404          # wrong method
            assert (await client.post("/api/session/unknown")).status == 404

    async def test_error_bodies_are_fixed_texts_with_codes(self):
        sessions = WebAppSessionManager(BOT_TOKEN)
        async with TestClient(TestServer(_app(sessions))) as client:
            raw = make_init_data(6)
            await client.post("/api/session", headers={"Authorization": f"MaxWebApp {raw}"})
            replay = await client.post("/api/session", headers={"Authorization": f"MaxWebApp {raw}"})
            assert replay.status == 401
            assert await replay.json() == {
                "ok": False, "code": "init_data_used",
                "error": "initData was already used; reopen the mini-app",
            }
            marker = "<img src=x onerror=alert(1)>"
            bad = await client.get("/api/me", headers=_auth(marker))
            assert bad.status == 401
            assert marker not in await bad.text()

    async def test_session_limit_is_503_not_401(self):
        sessions = WebAppSessionManager(BOT_TOKEN, max_sessions=1)
        async with TestClient(TestServer(_app(sessions))) as client:
            await client.post("/api/session", headers={"Authorization": f"MaxWebApp {make_init_data(1)}"})
            busy = await client.post("/api/session", headers={"Authorization": f"MaxWebApp {make_init_data(2)}"})
            assert busy.status == 503 and (await busy.json())["code"] == "busy"

    async def test_ticket_authorises_a_get_once_and_never_a_post(self):
        sessions = WebAppSessionManager(BOT_TOKEN)
        async with TestClient(TestServer(_app(sessions))) as client:
            key = (await (await client.post(
                "/api/session", headers={"Authorization": f"MaxWebApp {make_init_data(8)}"})).json())["key"]

            ticket = (await (await client.post("/api/session/ticket", headers=_auth(key))).json())["ticket"]
            assert (await client.post("/api/act", params={"ticket": ticket})).status == 404
            first = await client.get("/api/me", params={"ticket": ticket})
            assert await first.json() == {"user_id": 8, "has_session": True}
            second = await client.get("/api/me", params={"ticket": ticket})
            assert second.status == 401

    async def test_guessing_keys_is_counted_by_the_fail_guard(self):
        sessions = WebAppSessionManager(BOT_TOKEN)
        guard = WebAppFailGuard(max_failures=3, window=60, ban_seconds=300)
        async with TestClient(TestServer(_app(sessions, fail_guard=guard))) as client:
            key = (await (await client.post(
                "/api/session", headers={"Authorization": f"MaxWebApp {make_init_data(1)}"})).json())["key"]
            for _ in range(3):
                assert (await client.get("/api/me", headers=_auth("guess"))).status == 401
            # banned now: even the valid key gets the flat 404
            assert (await client.get("/api/me", headers=_auth(key))).status == 404

    async def test_custom_prefix_moves_the_session_endpoints_too(self):
        sessions = WebAppSessionManager(BOT_TOKEN)
        app = web.Application(middlewares=[
            WebAppMiddleware(bot_token=BOT_TOKEN, sessions=sessions, api_prefix="/a8f3e1"),
        ])
        app.router.add_get("/a8f3e1/me", _whoami)
        async with TestClient(TestServer(app)) as client:
            opened = await client.post("/a8f3e1/session", headers={"Authorization": f"MaxWebApp {make_init_data(2)}"})
            key = (await opened.json())["key"]
            assert (await client.get("/a8f3e1/me", headers=_auth(key))).status == 200
            # /api/session is outside the protected prefix: no such route at all
            assert (await client.post("/api/session")).status == 404

    async def test_without_sessions_behaviour_is_unchanged(self):
        async with TestClient(TestServer(_app())) as client:
            ok = await client.get("/api/me", headers={"Authorization": f"MaxWebApp {make_init_data(1)}"})
            assert await ok.json() == {"user_id": 1, "has_session": False}
            # no session endpoints appear by themselves
            resp = await client.post("/api/session", headers={"Authorization": f"MaxWebApp {make_init_data(1)}"})
            assert resp.status == 404


# ── event streams end with their authorisation ───────────────────────────────


async def _read_events(resp, until: str, limit: float = 5.0) -> list:
    """Read SSE event names from a response until `until` arrives or the stream ends."""
    names = []

    async def _read():
        async for raw in resp.content:
            line = raw.decode().strip()
            if line.startswith("event: "):
                names.append(line[len("event: "):])
                if names[-1] == until:
                    return

    await asyncio.wait_for(_read(), limit)
    return names


def _stream_app(streams: EventStreamManager, sessions=None, max_age: int = 86400) -> web.Application:
    app = web.Application(middlewares=[
        WebAppMiddleware(bot_token=BOT_TOKEN, sessions=sessions, max_age=max_age),
    ])

    async def events(request: web.Request) -> web.StreamResponse:
        return await streams.stream(request, user_id=request["webapp_init_data"].user.id, heartbeat_interval=1)

    app.router.add_get("/api/events", events)
    return app


class TestStreamsEndWithTheirAuthorisation:
    async def test_stream_opened_with_init_data_closes_when_it_expires(self):
        """
        Before the fix the age was checked only when the stream was opened:
        whoever connected in time kept receiving events indefinitely.
        """
        streams = EventStreamManager()
        raw = make_init_data(1, auth_date=int(time.time()) - 8)  # 2 s of life left with max_age=10
        async with TestClient(TestServer(_stream_app(streams, max_age=10))) as client:
            resp = await client.get("/api/events", params={"initData": raw})
            assert resp.status == 200
            started = time.monotonic()
            names = await _read_events(resp, until="auth_expired", limit=6)
            assert names == ["connected", "auth_expired"]
            assert time.monotonic() - started < 4.5  # at the deadline, not a heartbeat cycle later
            # ...and the server closed the connection: reading reaches the end
            # of the stream, with nothing after the auth_expired event.
            rest = await asyncio.wait_for(resp.content.read(), 3)
            assert b"event:" not in rest
            await asyncio.sleep(0.05)
            assert streams.connection_count() == 0

    async def test_no_event_is_delivered_after_the_deadline(self):
        streams = EventStreamManager()
        raw = make_init_data(1, auth_date=int(time.time()) - 9)  # ~1 s left
        async with TestClient(TestServer(_stream_app(streams, max_age=10))) as client:
            resp = await client.get("/api/events", params={"initData": raw})
            await asyncio.sleep(1.6)
            await streams.publish(1, "secret", {"text": "not for an expired credential"})
            body = (await asyncio.wait_for(resp.content.read(), 5)).decode()
            assert "auth_expired" in body
            assert "secret" not in body

    async def test_stream_without_a_deadline_stays_open(self):
        streams = EventStreamManager()
        raw = make_init_data(1)
        async with TestClient(TestServer(_stream_app(streams, max_age=0))) as client:  # 0 = no age check
            resp = await client.get("/api/events", params={"initData": raw})
            await asyncio.sleep(1.3)
            await streams.publish(1, "ping", {})
            assert await _read_events(resp, until="ping") == ["connected", "ping"]

    async def test_stream_of_a_session_closes_when_the_session_is_revoked(self):
        streams = EventStreamManager()
        sessions = WebAppSessionManager(BOT_TOKEN)
        async with TestClient(TestServer(_stream_app(streams, sessions))) as client:
            grant = await sessions.open(make_init_data(1))
            ticket = sessions.issue_ticket(grant.session).ticket
            resp = await client.get("/api/events", params={"ticket": ticket})
            assert resp.status == 200
            await asyncio.sleep(0.1)
            await sessions.revoke(grant.session)
            # an event published after revocation is not delivered; the stream ends instead
            await streams.publish(1, "secret", {})
            body = (await asyncio.wait_for(resp.content.read(), 5)).decode()
            assert "auth_expired" in body and "secret" not in body

    async def test_stream_of_a_session_closes_when_the_page_stops_renewing(self):
        clock = Clock(time.time())
        streams = EventStreamManager()
        sessions = WebAppSessionManager(BOT_TOKEN, clock=clock, key_ttl=900)
        async with TestClient(TestServer(_stream_app(streams, sessions))) as client:
            grant = await sessions.open(make_init_data(1, auth_date=clock.now))
            resp = await client.get("/api/events", params={"ticket": sessions.issue_ticket(grant.session).ticket})
            await asyncio.sleep(0.1)
            clock.advance(901)  # nobody renewed the key
            names = await _read_events(resp, until="auth_expired", limit=4)  # noticed within a heartbeat
            assert names[-1] == "auth_expired"

    async def test_stream_of_a_renewed_session_stays_open(self):
        clock = Clock(time.time())
        streams = EventStreamManager()
        sessions = WebAppSessionManager(BOT_TOKEN, clock=clock, key_ttl=900)
        async with TestClient(TestServer(_stream_app(streams, sessions))) as client:
            grant = await sessions.open(make_init_data(1, auth_date=clock.now))
            resp = await client.get("/api/events", params={"ticket": sessions.issue_ticket(grant.session).ticket})
            await asyncio.sleep(0.1)
            clock.advance(600)
            await sessions.refresh(grant.key)
            clock.advance(600)  # 1200 s after opening, but renewed at 600
            await asyncio.sleep(1.2)  # at least one authorisation check has run
            await streams.publish(1, "ping", {})
            assert (await _read_events(resp, until="ping"))[-1] == "ping"

    async def test_per_handler_validation_also_sets_the_deadline(self):
        """Bots that call get_init_data() themselves instead of the middleware."""
        streams = EventStreamManager()

        async def events(request: web.Request) -> web.StreamResponse:
            init_data = await get_init_data(request, BOT_TOKEN, max_age=10)
            return await streams.stream(request, user_id=init_data.user.id, heartbeat_interval=1)

        app = web.Application()
        app.router.add_get("/events", events)
        raw = make_init_data(1, auth_date=int(time.time()) - 9)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/events", params={"initData": raw})
            assert (await _read_events(resp, until="auth_expired", limit=5))[-1] == "auth_expired"

    async def test_explicit_arguments_override_the_request(self):
        streams = EventStreamManager()
        raw = make_init_data(1, auth_date=int(time.time()) - 9)

        async def events(request: web.Request) -> web.StreamResponse:
            return await streams.stream(request, user_id=1, heartbeat_interval=1, deadline=None, alive=None)

        app = web.Application(middlewares=[WebAppMiddleware(bot_token=BOT_TOKEN, max_age=10)])
        app.router.add_get("/api/events", events)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/api/events", params={"initData": raw})
            await asyncio.sleep(1.5)  # the initData has expired by now
            await streams.publish(1, "ping", {})
            assert (await _read_events(resp, until="ping"))[-1] == "ping"


# ── the demo really uses what the documentation describes ────────────────────


def _load_demo(monkeypatch):
    import importlib.util
    from pathlib import Path

    monkeypatch.setenv("MAX_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("WEBAPP_SESSION_DB", "")  # memory only: the test leaves no file behind
    path = Path(__file__).parents[1] / "examples/webapp_bot.py"
    spec = importlib.util.spec_from_file_location("offline_webapp_demo_sessions", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestDemoUsesSessions:
    async def test_demo_api_works_through_a_session_and_refuses_raw_init_data(self, monkeypatch):
        demo = _load_demo(monkeypatch)
        async with TestClient(TestServer(demo.build_web_app())) as client:
            raw = make_init_data(77)
            refused = await client.get("/api/me", headers={"Authorization": f"MaxWebApp {raw}"})
            assert refused.status == 401 and (await refused.json())["code"] == "session_required"

            opened = await client.post("/api/session", headers={"Authorization": f"MaxWebApp {raw}"})
            assert opened.status == 200
            key = (await opened.json())["key"]

            me = await client.get("/api/me", headers=_auth(key))
            assert (await me.json())["user"]["id"] == 77
            auth = await client.post("/api/auth", headers=_auth(key))
            assert auth.status == 200

            ticket = (await (await client.post("/api/session/ticket", headers=_auth(key))).json())["ticket"]
            stream = await client.get("/api/events", params={"ticket": ticket})
            assert stream.status == 200
            assert await _read_events(stream, until="connected") == ["connected"]
            stream.close()

    def test_demo_pages_never_put_a_credential_into_a_url(self):
        """
        The pages are what people copy. None of them may build a URL with
        initData or talk to the API around the session.
        """
        from pathlib import Path

        pages = sorted((Path(__file__).parents[1] / "examples/webapp").glob("*.html"))
        assert len(pages) >= 4
        for page in pages:
            text = page.read_text(encoding="utf-8")
            assert "initData=" not in text, page.name
            assert "MaxWebApp " not in text, page.name          # only max-bridge.js sends it, once
            assert "new EventSource(" not in text, page.name    # streams go through session.events()
            assert "createSession(" in text, page.name


# ── page-side scripts (Node) ─────────────────────────────────────────────────


@pytest.mark.parametrize("script", ["test_max_bridge.js", "test_max_session.js"])
def test_page_side_scripts_pass_under_node(script):
    """
    The browser half of the WebApp code (examples/webapp/max-bridge.js) has
    its own checks written for Node. Running them from here keeps one command
    — pytest — as the whole automated suite.
    """
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    run = subprocess.run(
        [node, str(Path(__file__).parent / script)], capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0, run.stdout + run.stderr
