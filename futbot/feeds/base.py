"""A websocket feed that keeps itself alive.

Every feed (Coinbase, Kraken, Kalshi, ...) is built on `WsFeed`, which:
  * connects, sends the feed's subscribe messages, then reads forever;
  * reconnects automatically if the connection drops or errors;
  * reconnects if no message arrives for `stale_seconds` (a "silent" drop);
  * waits a little longer after each consecutive failure (1s, 2s, 4s ... up
    to 60s, with some randomness) so we don't hammer a server that is down;
  * keeps simple health counters that the recorder prints every minute.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

import aiohttp

from typing import Protocol


class Writer(Protocol):
    def write(self, rec: dict) -> None: ...


log = logging.getLogger(__name__)


class ReconnectNow(Exception):
    """Raised by a feed's message handler to force a clean reconnect."""


class FeedStats:
    def __init__(self) -> None:
        self.messages = 0
        self.messages_since_report = 0
        self.reconnects = 0
        self.last_message_mono: float | None = None
        self.connected = False
        self.last_error: str = ""
        # monotonic time the feed went down (or was created); None while up
        self.disconnected_since: float | None = time.monotonic()

    def disconnected_for(self) -> float:
        if self.disconnected_since is None:
            return 0.0
        return time.monotonic() - self.disconnected_since

    def seconds_since_message(self) -> float | None:
        if self.last_message_mono is None:
            return None
        return time.monotonic() - self.last_message_mono


class WsFeed:
    name: str = "feed"
    role: str = ""
    ping_interval: float | None = None   # app-level pings for feeds that need them

    def __init__(self, writer: Writer, url: str, stale_seconds: float = 30,
                 store_raw: bool = True, session: aiohttp.ClientSession | None = None,
                 max_backoff: float = 60.0):
        self.writer = writer
        self.url = url
        self.stale_seconds = stale_seconds
        self.store_raw = store_raw
        self._session = session
        self.max_backoff = max_backoff
        self.stats = FeedStats()
        self.ws: aiohttp.ClientWebSocketResponse | None = None

    # ---- hooks for subclasses -------------------------------------------
    def headers(self) -> dict[str, str]:
        return {}

    async def on_open(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Send subscription messages."""

    async def on_message(self, text: str, recv_ns: int) -> None:
        raise NotImplementedError

    async def on_close(self) -> None:
        """Reset any per-connection state (e.g. order books)."""

    async def app_ping(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Send an application-level ping (only if ping_interval is set)."""

    # ---- helpers ---------------------------------------------------------
    def emit(self, kind: str, recv_ns: int, raw: str | None = None, **fields: Any) -> None:
        rec: dict[str, Any] = {"ts": recv_ns, "src": self.name, "kind": kind}
        if self.role:
            rec["role"] = self.role
        rec.update(fields)
        if raw is not None and self.store_raw:
            rec["raw"] = raw
        self.writer.write(rec)

    async def send_json(self, obj: Any) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.send_json(obj)

    # ---- main loop -------------------------------------------------------
    async def run(self) -> None:
        own_session = self._session is None
        session = self._session or aiohttp.ClientSession()
        failures = 0
        try:
            while True:
                started = time.monotonic()
                try:
                    await self._connect_once(session)
                    reason = "closed by server"
                except asyncio.CancelledError:
                    raise
                except ReconnectNow as e:
                    reason = f"reconnect requested: {e}"
                except asyncio.TimeoutError:
                    reason = f"no data for {self.stale_seconds}s (stale)"
                except Exception as e:  # network errors, bad handshakes, ...
                    reason = f"{type(e).__name__}: {e}"
                self.stats.connected = False
                if self.stats.disconnected_since is None:
                    self.stats.disconnected_since = time.monotonic()
                self.stats.last_error = reason
                self.stats.reconnects += 1
                try:
                    await self.on_close()
                except Exception:
                    log.exception("%s: on_close failed", self.name)
                self.emit("disconnect", time.time_ns(), reason=reason)
                # A connection that stayed up a while counts as healthy.
                failures = 0 if time.monotonic() - started > 60 else failures + 1
                delay = min(self.max_backoff, 2 ** max(0, failures - 1)) * random.uniform(0.7, 1.3)
                log.warning("%s disconnected (%s); reconnecting in %.1fs", self.name, reason, delay)
                await asyncio.sleep(delay)
        finally:
            if own_session:
                await session.close()

    async def _connect_once(self, session: aiohttp.ClientSession) -> None:
        async with session.ws_connect(
            self.url, headers=self.headers(), heartbeat=20, autoping=True,
            max_msg_size=64 * 1024 * 1024, timeout=aiohttp.ClientWSTimeout(ws_close=10),
        ) as ws:
            self.ws = ws
            self.stats.connected = True
            self.stats.disconnected_since = None
            log.info("%s connected to %s", self.name, self.url)
            self.emit("connect", time.time_ns(), url=self.url)
            await self.on_open(ws)
            pinger = asyncio.create_task(self._pinger(ws)) if self.ping_interval else None
            try:
                while True:
                    msg = await ws.receive(timeout=self.stale_seconds)
                    if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                        recv_ns = time.time_ns()
                        self.stats.messages += 1
                        self.stats.messages_since_report += 1
                        self.stats.last_message_mono = time.monotonic()
                        text = msg.data if msg.type == aiohttp.WSMsgType.TEXT else msg.data.decode()
                        await self.on_message(text, recv_ns)
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING,
                                      aiohttp.WSMsgType.CLOSED):
                        return
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        raise ConnectionError(f"websocket error: {ws.exception()}")
            finally:
                if pinger:
                    pinger.cancel()
                self.ws = None

    async def _pinger(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while not ws.closed:
            await asyncio.sleep(self.ping_interval or 30)
            try:
                await self.app_ping(ws)
            except Exception:
                return
