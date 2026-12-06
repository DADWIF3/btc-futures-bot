"""Price feeds from crypto exchanges.

Spot exchanges below are the ones CF Benchmarks currently uses to compute
BRTI, the index Kalshi settles on (CF "Constituent Exchanges" list v13.7,
24 Aug 2026: Bitstamp, Coinbase, Kraken, Gemini, Bullish, Crypto.com,
LMAX Digital). LMAX Digital and Bullish are not included yet: LMAX needs an
institutional account and Bullish can be added later if it proves useful.
The exact BRTI value is recorded separately from Kalshi's own feed.

Every feed writes normalized records:
    kind="bbo"    best bid/ask:  bid, ask, bid_sz, ask_sz
    kind="trade"  a trade:       px, sz, side ("buy"/"sell" = taker side)
    kind="perp_ctx" perpetual extras: mark, index, funding (when available)
plus  sym (symbol) and t_ex (exchange's own timestamp in ms, when given).
BBO records are only written when the best bid or ask actually changes.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any

from .base import ReconnectNow, WsFeed

log = logging.getLogger(__name__)


def _f(x: Any) -> float | None:
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _iso_ms(s: str | None) -> int | None:
    """ISO-8601 time string -> milliseconds since 1970."""
    if not s:
        return None
    try:
        s = s.replace("Z", "+00:00")
        # trim fractional seconds to 6 digits for fromisoformat
        if "." in s:
            head, rest = s.split(".", 1)
            frac = "".join(ch for ch in rest if ch.isdigit())
            tz = rest[len(frac):]
            s = f"{head}.{frac[:6]}{tz}"
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except ValueError:
        return None


class SymbolFeed(WsFeed):
    def __init__(self, *args: Any, symbol: str, role: str = "", **kw: Any):
        super().__init__(*args, **kw)
        self.symbol = symbol
        self.role = role
        self._last_bbo: tuple | None = None

    def emit_bbo(self, recv_ns: int, bid, ask, bid_sz=None, ask_sz=None,
                 t_ex: int | None = None, raw: str | None = None) -> None:
        key = (bid, ask)
        if key == self._last_bbo or bid is None and ask is None:
            return
        self._last_bbo = key
        self.emit("bbo", recv_ns, raw, sym=self.symbol, t_ex=t_ex,
                  bid=bid, ask=ask, bid_sz=bid_sz, ask_sz=ask_sz)

    def emit_trade(self, recv_ns: int, px, sz, side: str | None,
                   t_ex: int | None = None, raw: str | None = None, **extra: Any) -> None:
        self.emit("trade", recv_ns, raw, sym=self.symbol, t_ex=t_ex,
                  px=px, sz=sz, side=side, **extra)

    async def on_close(self) -> None:
        self._last_bbo = None


# --------------------------------------------------------------------- spot

class CoinbaseFeed(SymbolFeed):
    """Coinbase Exchange public feed, "ticker" channel (one message per trade,
    carrying the trade and the best bid/ask right after it)."""
    name = "coinbase"

    async def on_open(self, ws):
        await ws.send_json({"type": "subscribe", "product_ids": [self.symbol],
                            "channels": ["ticker"]})

    async def on_message(self, text, recv_ns):
        m = json.loads(text)
        t = m.get("type")
        if t == "ticker":
            t_ex = _iso_ms(m.get("time"))
            # Coinbase documents "side" as the maker side on match messages; we
            # have not confirmed its meaning on ticker messages, so it is kept
            # as side_raw rather than guessed.
            self.emit_trade(recv_ns, _f(m.get("price")), _f(m.get("last_size")), None,
                            t_ex, raw=text, side_raw=m.get("side"), trade_id=m.get("trade_id"))
            self.emit_bbo(recv_ns, _f(m.get("best_bid")), _f(m.get("best_ask")),
                          _f(m.get("best_bid_size")), _f(m.get("best_ask_size")), t_ex)
        elif t == "error":
            raise ReconnectNow(f"coinbase error: {m.get('message')} {m.get('reason')}")


class KrakenFeed(SymbolFeed):
    """Kraken spot websocket v2: "ticker" (on every best bid/ask change) and "trade"."""
    name = "kraken"

    async def on_open(self, ws):
        await ws.send_json({"method": "subscribe", "params": {
            "channel": "ticker", "symbol": [self.symbol], "event_trigger": "bbo"}})
        await ws.send_json({"method": "subscribe", "params": {
            "channel": "trade", "symbol": [self.symbol], "snapshot": False}})

    async def on_message(self, text, recv_ns):
        m = json.loads(text)
        ch = m.get("channel")
        if ch == "ticker":
            for d in m.get("data", []):
                self.emit_bbo(recv_ns, _f(d.get("bid")), _f(d.get("ask")),
                              _f(d.get("bid_qty")), _f(d.get("ask_qty")),
                              _iso_ms(d.get("timestamp")), raw=text)
        elif ch == "trade":
            for d in m.get("data", []):
                self.emit_trade(recv_ns, _f(d.get("price")), _f(d.get("qty")),
                                d.get("side"), _iso_ms(d.get("timestamp")), raw=text,
                                trade_id=d.get("trade_id"))
        elif m.get("method") == "subscribe" and m.get("success") is False:
            raise ReconnectNow(f"kraken subscribe failed: {m.get('error')}")


class BitstampFeed(SymbolFeed):
    """Bitstamp: live trades + top-100 order book (we keep only best bid/ask)."""
    name = "bitstamp"

    async def on_open(self, ws):
        for ch in (f"live_trades_{self.symbol}", f"order_book_{self.symbol}"):
            await ws.send_json({"event": "bts:subscribe", "data": {"channel": ch}})

    async def on_message(self, text, recv_ns):
        m = json.loads(text)
        ev, ch, d = m.get("event"), m.get("channel", ""), m.get("data") or {}
        if ev == "trade" and ch.startswith("live_trades"):
            side = {0: "buy", 1: "sell"}.get(d.get("type"))
            t_ex = int(int(d["microtimestamp"]) / 1000) if d.get("microtimestamp") else None
            self.emit_trade(recv_ns, _f(d.get("price_str") or d.get("price")),
                            _f(d.get("amount_str") or d.get("amount")), side, t_ex,
                            raw=text, trade_id=d.get("id"))
        elif ev == "data" and ch.startswith("order_book"):
            bids, asks = d.get("bids") or [], d.get("asks") or []
            t_ex = int(int(d["microtimestamp"]) / 1000) if d.get("microtimestamp") else None
            # raw book messages are large; keep only the best levels
            self.emit_bbo(recv_ns,
                          _f(bids[0][0]) if bids else None, _f(asks[0][0]) if asks else None,
                          _f(bids[0][1]) if bids else None, _f(asks[0][1]) if asks else None,
                          t_ex)
        elif ev == "bts:request_reconnect":
            raise ReconnectNow("bitstamp asked us to reconnect")


class GeminiFeed(SymbolFeed):
    """Gemini v2 market data, "l2" channel: full book updates plus trades.
    We rebuild the book to get best bid/ask."""
    name = "gemini"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}

    async def on_open(self, ws):
        self.bids.clear(); self.asks.clear()
        await ws.send_json({"type": "subscribe",
                            "subscriptions": [{"name": "l2", "symbols": [self.symbol]}]})

    async def on_close(self):
        await super().on_close()
        self.bids.clear(); self.asks.clear()

    async def on_message(self, text, recv_ns):
        m = json.loads(text)
        t = m.get("type")
        if t == "l2_updates":
            for side, px, qty in m.get("changes", []):
                book = self.bids if side == "buy" else self.asks
                p, q = float(px), float(qty)
                if q == 0:
                    book.pop(p, None)
                else:
                    book[p] = q
            bb = max(self.bids) if self.bids else None
            ba = min(self.asks) if self.asks else None
            self.emit_bbo(recv_ns, bb, ba, self.bids.get(bb), self.asks.get(ba))
            # the first l2 message also carries recent trades; ignore those
        elif t == "trade":
            self.emit_trade(recv_ns, _f(m.get("price")), _f(m.get("quantity")),
                            m.get("side"), m.get("timestamp"), raw=text,
                            trade_id=m.get("event_id"))


class CryptoComFeed(SymbolFeed):
    """Crypto.com Exchange v1 market websocket: ticker + trades.
    The server sends heartbeats that MUST be answered or it disconnects."""
    name = "cryptocom"

    async def on_open(self, ws):
        import asyncio
        await asyncio.sleep(1)  # Crypto.com asks clients to wait 1s after connecting
        await ws.send_json({"id": 1, "method": "subscribe", "nonce": int(time.time() * 1000),
                            "params": {"channels": [f"ticker.{self.symbol}",
                                                    f"trade.{self.symbol}"]}})

    async def on_message(self, text, recv_ns):
        m = json.loads(text)
        if m.get("method") == "public/heartbeat":
            await self.send_json({"id": m.get("id"), "method": "public/respond-heartbeat"})
            return
        if m.get("code") not in (None, 0):
            raise ReconnectNow(f"crypto.com error code {m.get('code')}: {m.get('message')}")
        r = m.get("result") or {}
        ch = r.get("channel")
        if ch == "ticker":
            for d in r.get("data", []):
                # b = best bid, k = best ask, bs/ks = sizes, t = time (ms)
                self.emit_bbo(recv_ns, _f(d.get("b")), _f(d.get("k")),
                              _f(d.get("bs")), _f(d.get("ks")), d.get("t"), raw=text)
        elif ch == "trade":
            for d in r.get("data", []):
                side = (d.get("s") or "").lower() or None
                self.emit_trade(recv_ns, _f(d.get("p")), _f(d.get("q")), side,
                                d.get("t"), raw=text, trade_id=d.get("d"))


# --------------------------------------------------------------------- perps

class HyperliquidFeed(SymbolFeed):
    """Hyperliquid BTC perpetual: best bid/ask, trades, and mark/oracle/funding."""
    name = "hyperliquid"
    ping_interval = 30  # Hyperliquid drops connections idle for 60s

    async def on_open(self, ws):
        for sub in ({"type": "bbo", "coin": self.symbol},
                    {"type": "trades", "coin": self.symbol},
                    {"type": "activeAssetCtx", "coin": self.symbol}):
            await ws.send_json({"method": "subscribe", "subscription": sub})

    async def app_ping(self, ws):
        await ws.send_json({"method": "ping"})

    async def on_message(self, text, recv_ns):
        m = json.loads(text)
        ch, d = m.get("channel"), m.get("data")
        if ch == "bbo" and isinstance(d, dict):
            levels = list(d.get("bbo") or []) + [None, None]
            bid, ask = levels[0] or {}, levels[1] or {}
            self.emit_bbo(recv_ns, _f(bid.get("px")), _f(ask.get("px")),
                          _f(bid.get("sz")), _f(ask.get("sz")), d.get("time"), raw=text)
        elif ch == "trades" and isinstance(d, list):
            for t in d:
                side = {"B": "buy", "A": "sell"}.get(t.get("side"))
                self.emit_trade(recv_ns, _f(t.get("px")), _f(t.get("sz")), side,
                                t.get("time"), raw=text, trade_id=t.get("tid"))
        elif ch == "activeAssetCtx" and isinstance(d, dict):
            c = d.get("ctx") or {}
            self.emit("perp_ctx", recv_ns, text, sym=self.symbol, mark=_f(c.get("markPx")),
                      index=_f(c.get("oraclePx")), mid=_f(c.get("midPx")),
                      funding=_f(c.get("funding")), open_interest=_f(c.get("openInterest")))
        elif ch == "error":
            raise ReconnectNow(f"hyperliquid error: {d}")


class KrakenFuturesFeed(SymbolFeed):
    """Kraken Futures perpetual (PF_XBTUSD) "ticker" feed."""
    name = "kraken_futures"
    ping_interval = 30

    async def on_open(self, ws):
        await ws.send_json({"event": "subscribe", "feed": "ticker",
                            "product_ids": [self.symbol]})

    async def app_ping(self, ws):
        await ws.ping()

    async def on_message(self, text, recv_ns):
        m = json.loads(text)
        if m.get("feed") == "ticker" and m.get("product_id") == self.symbol:
            t_ex = m.get("time")
            self.emit_bbo(recv_ns, _f(m.get("bid")), _f(m.get("ask")),
                          _f(m.get("bid_size")), _f(m.get("ask_size")), t_ex, raw=text)
            self.emit("perp_ctx", recv_ns, None, sym=self.symbol, t_ex=t_ex,
                      mark=_f(m.get("markPrice")), index=_f(m.get("index")),
                      last=_f(m.get("last")), funding=_f(m.get("funding_rate")),
                      open_interest=_f(m.get("openInterest")))
        elif m.get("event") == "error":
            raise ReconnectNow(f"kraken futures error: {m.get('message')}")


class BinanceFuturesFeed(SymbolFeed):
    """Binance USD-M BTCUSDT perpetual (blocked from US addresses)."""
    name = "binance_futures"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        s = self.symbol.lower()
        self.url = f"{self.url}?streams={s}@bookTicker/{s}@aggTrade/{s}@markPrice@1s"
        self._last_ctx_s = 0

    async def on_message(self, text, recv_ns):
        m = json.loads(text)
        d = m.get("data") or {}
        e = d.get("e")
        if e == "bookTicker":
            # very high volume: don't keep raw, and only write on change
            self.emit_bbo(recv_ns, _f(d.get("b")), _f(d.get("a")), _f(d.get("B")),
                          _f(d.get("A")), d.get("T"))
        elif e == "aggTrade":
            side = "sell" if d.get("m") else "buy"  # m = buyer is maker -> taker sold
            self.emit_trade(recv_ns, _f(d.get("p")), _f(d.get("q")), side, d.get("T"),
                            raw=text, trade_id=d.get("a"))
        elif e == "markPriceUpdate":
            self.emit("perp_ctx", recv_ns, text, sym=self.symbol, t_ex=d.get("E"),
                      mark=_f(d.get("p")), index=_f(d.get("i")), funding=_f(d.get("r")))


FEED_CLASSES: dict[str, type[SymbolFeed]] = {
    "coinbase": CoinbaseFeed,
    "kraken": KrakenFeed,
    "bitstamp": BitstampFeed,
    "gemini": GeminiFeed,
    "cryptocom": CryptoComFeed,
    "hyperliquid": HyperliquidFeed,
    "kraken_futures": KrakenFuturesFeed,
    "binance_futures": BinanceFuturesFeed,
}
