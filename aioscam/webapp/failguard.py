"""
Per-IP failed-auth tracking for :class:`~aioscam.webapp.aiohttp.WebAppMiddleware`.

Slows down automated probing against the WebApp API surface: after
``max_failures`` failed ``initData`` validations from the same address
within ``window`` seconds, further requests from that address get a plain
404 — indistinguishable from a route that was never registered — for
``ban_seconds``, without even attempting validation.

This is a defense-in-depth speed bump against blind scanners, not a
substitute for the HMAC signature check ``WebAppMiddleware`` already does.

Usage::

    from aioscam.webapp.aiohttp import WebAppMiddleware, WebAppFailGuard

    guard = WebAppFailGuard(max_failures=20, window=60, ban_seconds=300)
    app.middlewares.append(WebAppMiddleware(bot_token=BOT_TOKEN, fail_guard=guard))

Behind a reverse proxy (nginx, a load balancer) every request reaches the
application from the proxy's address. Tell the middleware which proxies to
trust, otherwise one scanner gets *every* user banned together::

    WebAppMiddleware(bot_token=BOT_TOKEN, fail_guard=guard,
                     trusted_proxies=["127.0.0.1", "10.0.0.0/8"])
"""

import ipaddress
import time
from collections import OrderedDict, deque
from typing import Any, Deque, Iterable, List, Optional, Union

_Network = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


def parse_trusted_proxies(proxies: Optional[Iterable[str]]) -> List[_Network]:
    """Turn addresses / CIDR ranges into networks; raises ValueError on bad input."""
    return [ipaddress.ip_network(str(item).strip(), strict=False) for item in (proxies or ())]


def _is_trusted(address: str, networks: List[_Network]) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in network for network in networks)


def client_address(request: Any, trusted_proxies: Optional[List[_Network]] = None) -> str:
    """
    The address a request really came from.

    Without ``trusted_proxies`` this is the socket peer (``request.remote``):
    forwarding headers are client-controlled and are ignored. When the peer is
    a trusted proxy, ``X-Forwarded-For`` is walked from the right — the first
    hop that is not itself a trusted proxy is the client. A client cannot
    forge that hop, only prepend entries to the left of it. ``X-Real-IP`` is
    the fallback when the proxy sets only that header.
    """
    remote = getattr(request, "remote", None) or ""
    if not trusted_proxies or not _is_trusted(remote, trusted_proxies):
        return remote

    headers = getattr(request, "headers", {}) or {}
    forwarded = headers.get("X-Forwarded-For", "")
    for hop in reversed([part.strip() for part in forwarded.split(",") if part.strip()]):
        if not _is_trusted(hop, trusted_proxies):
            return hop
    real_ip = (headers.get("X-Real-IP") or "").strip()
    return real_ip or remote


class WebAppFailGuard:
    """In-memory sliding-window failed-auth tracker, keyed by remote address."""

    def __init__(
        self,
        max_failures: int = 20,
        window: float = 60.0,
        ban_seconds: float = 300.0,
        max_tracked: int = 10000,
    ) -> None:
        """
        Args:
            max_failures: Failures within ``window`` that trigger a ban.
            window: Sliding window length, seconds.
            ban_seconds: Ban duration, seconds.
            max_tracked: Upper bound on remembered addresses. The least
                recently seen ones are forgotten first, so a flood of
                distinct (or spoofed) addresses cannot grow memory forever.
        """
        self.max_failures = max_failures
        self.window = window
        self.ban_seconds = ban_seconds
        self.max_tracked = max(1, max_tracked)
        self._failures: "OrderedDict[str, Deque[float]]" = OrderedDict()
        self._banned_until: "OrderedDict[str, float]" = OrderedDict()

    def is_banned(self, address: str) -> bool:
        """Check whether ``address`` is currently banned."""
        until = self._banned_until.get(address)
        if until is None:
            return False
        if until <= time.monotonic():
            del self._banned_until[address]
            return False
        return True

    def record_failure(self, address: str) -> None:
        """Record one failed-auth attempt from ``address``; ban it if over threshold."""
        now = time.monotonic()
        bucket = self._failures.get(address)
        if bucket is None:
            bucket = self._failures[address] = deque()
        self._failures.move_to_end(address)
        bucket.append(now)

        cutoff = now - self.window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

        if len(bucket) >= self.max_failures:
            self._banned_until[address] = now + self.ban_seconds
            self._banned_until.move_to_end(address)
            del self._failures[address]

        self._prune(now)

    def _prune(self, now: float) -> None:
        """Keep both tables within ``max_tracked`` entries."""
        while len(self._failures) > self.max_tracked:
            self._failures.popitem(last=False)
        if len(self._banned_until) > self.max_tracked:
            for address in [a for a, until in self._banned_until.items() if until <= now]:
                del self._banned_until[address]
            while len(self._banned_until) > self.max_tracked:
                self._banned_until.popitem(last=False)
