"""
Server-Sent Events manager for Max WebApp ↔ Bot two-way communication.

Bot pushes events to connected WebApp clients in real-time.
WebApp subscribes via GET /api/events (SSE stream).

Usage::

    manager = EventStreamManager()

    # In bot handler — push event to user's WebApp
    await manager.publish(user_id=123, event="message", data={"text": "Hello!"})

    # In aiohttp handler — stream events to WebApp
    async def handle_events(request):
        user_id = request["webapp_init_data"].user.id
        return await manager.stream(request, user_id=user_id)

Resource limits (all configurable in the constructor): a user may hold a
limited number of streams — opening one more closes that user's oldest; the
server as a whole accepts a limited number; each stream buffers a limited
number of undelivered events and drops the oldest when a client stalls.
Without these limits one authenticated user could exhaust the server by
opening streams, and one stalled tab could grow memory without bound.

A stream ends together with the credential that opened it. Authorisation is
checked when the stream is opened; without an end the holder of a string
that has since expired — or of a session that has since been closed — would
keep receiving events for as long as the connection lasts. ``stream()``
therefore takes a ``deadline`` and an ``alive`` check; by default both come
from the request, where ``WebAppMiddleware`` / ``get_init_data`` put them.
Before closing, the stream sends an ``auth_expired`` event so the page can
tell "authorisation ended" from "connection lost".
"""

import asyncio
import json
import logging
import time
from typing import Callable, Dict, List, Optional

from aiohttp import web

logger = logging.getLogger(__name__)

# Sentinel put into a queue to make its stream loop end.
_CLOSE = object()
# Default for stream(deadline=..., alive=...): take the value from the request.
_FROM_REQUEST = object()
# Name of the event sent right before a stream is closed for authorisation reasons.
AUTH_EXPIRED_EVENT = "auth_expired"


def _request_value(request, key: str):
    try:
        return request.get(key)
    except Exception:
        return None  # a request stand-in without mapping access


class EventStreamManager:
    """
    Manages SSE connections per user_id.

    Each user can have multiple active WebApp tabs — all receive events.
    """

    def __init__(
        self,
        max_connections_per_user: int = 8,
        max_connections: int = 2000,
        queue_size: int = 256,
    ):
        """
        Args:
            max_connections_per_user: Streams one user may hold at once. A
                further stream evicts that user's oldest one (tabs that were
                closed without a clean disconnect are the usual victims).
            max_connections: Streams the manager accepts in total; beyond
                that new subscribers get HTTP 503.
            queue_size: Undelivered events buffered per stream. When a client
                does not read, the oldest buffered event is dropped.
        """
        self.max_connections_per_user = max(1, max_connections_per_user)
        self.max_connections = max(1, max_connections)
        self.queue_size = max(1, queue_size)
        self._queues: Dict[int, List[asyncio.Queue]] = {}

    def _connect(self, user_id: int) -> asyncio.Queue:
        conns = self._queues.setdefault(user_id, [])
        while len(conns) >= self.max_connections_per_user:
            oldest = conns.pop(0)
            self._put(oldest, _CLOSE)  # its stream loop ends and cleans up
            logger.debug(f"SSE user={user_id}: oldest connection evicted (per-user limit)")
        q: asyncio.Queue = asyncio.Queue(maxsize=self.queue_size)
        conns.append(q)
        logger.debug(f"SSE connect user={user_id} total_connections={len(conns)}")
        return q

    def _disconnect(self, user_id: int, q: asyncio.Queue) -> None:
        conns = self._queues.get(user_id, [])
        try:
            conns.remove(q)
        except ValueError:
            pass
        if not conns:
            self._queues.pop(user_id, None)
        logger.debug(f"SSE disconnect user={user_id}")

    @staticmethod
    def _put(q: asyncio.Queue, item) -> None:
        """Enqueue without blocking; a full queue loses its oldest item."""
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
            q.put_nowait(item)

    async def publish(self, user_id: int, event: str, data: dict) -> int:
        """
        Push an event to all WebApp connections for a user.

        Never blocks on a slow client. Returns number of connections that
        received the event.
        """
        conns = list(self._queues.get(user_id, []))
        for q in conns:
            self._put(q, {"event": event, "data": data})
        return len(conns)

    async def broadcast(self, event: str, data: dict) -> int:
        """Push event to ALL connected users. Returns total connections notified."""
        total = 0
        for user_id in list(self._queues.keys()):
            total += await self.publish(user_id, event, data)
        return total

    def active_users(self) -> List[int]:
        return list(self._queues.keys())

    def connection_count(self, user_id: Optional[int] = None) -> int:
        if user_id is not None:
            return len(self._queues.get(user_id, []))
        return sum(len(v) for v in self._queues.values())

    async def stream(
        self,
        request: web.Request,
        user_id: int,
        heartbeat_interval: int = 25,
        *,
        deadline=_FROM_REQUEST,
        alive=_FROM_REQUEST,
    ) -> web.StreamResponse:
        """
        SSE stream handler. Keeps the connection open until the client
        disconnects or the authorisation behind it ends.

        Args:
            request: Incoming request.
            user_id: Whose events to deliver.
            heartbeat_interval: Seconds between keep-alive comments.
            deadline: Unix time at which the stream must end, or ``None`` for
                no limit. By default taken from the request (the moment the
                initData expires, or the session's age limit).
            alive: Callable returning ``False`` once the stream's session has
                ended, or ``None``. Checked before every event and at least
                every ``heartbeat_interval`` seconds. By default taken from
                the request.

        Usage in aiohttp handler::

            return await manager.stream(request, user_id=init_data.user.id)
        """
        if deadline is _FROM_REQUEST:
            deadline = _request_value(request, "webapp_auth_deadline")
        if alive is _FROM_REQUEST:
            alive = _request_value(request, "webapp_auth_alive")
        # Anything that is not a plain number / callable means "no limit".
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
            deadline = None
        check_alive: Optional[Callable[[], bool]] = alive if callable(alive) else None

        def authorised() -> bool:
            if deadline is not None and time.time() >= deadline:
                return False
            return check_alive is None or bool(check_alive())

        if self.connection_count() >= self.max_connections and not self._queues.get(user_id):
            # A user who already has streams gets their oldest one replaced
            # instead; a brand-new subscriber is turned away when full.
            return web.json_response(
                {"ok": False, "error": "Too many event streams"}, status=503,
                headers={"Retry-After": "30"},
            )

        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )
        await response.prepare(request)

        q = self._connect(user_id)
        try:
            await _send_sse(response, "connected", {"user_id": user_id})

            while True:
                # Checked before every wait and therefore before every event:
                # nothing is delivered once the authorisation has ended.
                if not authorised():
                    await _send_sse(response, AUTH_EXPIRED_EVENT, {"code": "expired"})
                    break
                timeout = float(heartbeat_interval)
                if deadline is not None:
                    # Wake up exactly at the deadline instead of a heartbeat later.
                    timeout = max(0.0, min(timeout, deadline - time.time()))
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    if authorised():
                        await response.write(b": heartbeat\n\n")
                    continue
                if msg is _CLOSE:
                    break
                if not authorised():
                    continue  # the loop head sends auth_expired and ends the stream
                await _send_sse(response, msg["event"], msg["data"])
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self._disconnect(user_id, q)

        return response


async def _send_sse(response: web.StreamResponse, event: str, data: dict) -> None:
    # A line break inside the event name would start a new SSE field.
    name = str(event).replace("\r", " ").replace("\n", " ")
    payload = f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
    await response.write(payload.encode())
