"""Candles built from live price updates (copied from the Kalshi bot's desk)."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass


@dataclass
class Candle:
    t: int              # minute start, seconds since 1970
    o: float
    h: float
    l: float
    c: float
    v: float = 0.0      # total traded size (BTC)
    vb: float = 0.0     # aggressive-buy size
    vs: float = 0.0     # aggressive-sell size

    def as_dict(self) -> dict:
        return {"t": self.t, "o": self.o, "h": self.h, "l": self.l, "c": self.c,
                "v": round(self.v, 6), "vb": round(self.vb, 6), "vs": round(self.vs, 6)}


class CandleBuilder:
    """Builds 1-minute candles from price updates and trades.

    Price updates (mid prices or index values) move OHLC; trades also add
    volume. A minute with no update copies the previous close, so the chart
    has no holes.
    """

    def __init__(self, interval: int = 60, keep: int = 240):
        self.interval = interval
        self.candles: deque[Candle] = deque(maxlen=keep)

    def _bucket(self, t: float) -> int:
        return int(t // self.interval) * self.interval

    def _current(self, t: float, price: float) -> Candle:
        b = self._bucket(t)
        if self.candles and self.candles[-1].t == b:
            return self.candles[-1]
        if self.candles and b < self.candles[-1].t:
            # late update for an older minute: fold it into that minute if kept
            for c in reversed(self.candles):
                if c.t == b:
                    return c
            return self.candles[-1]
        if self.candles:
            last = self.candles[-1]
            gap = last.t + self.interval
            while gap < b:   # fill silent minutes with flat candles
                self.candles.append(Candle(gap, last.c, last.c, last.c, last.c))
                gap += self.interval
            prev_close = self.candles[-1].c
            c = Candle(b, prev_close, max(prev_close, price), min(prev_close, price), price)
        else:
            c = Candle(b, price, price, price, price)
        self.candles.append(c)
        return c

    def price(self, t: float, price: float) -> None:
        if price is None or price <= 0:
            return
        c = self._current(t, price)
        c.h = max(c.h, price)
        c.l = min(c.l, price)
        if c is self.candles[-1]:
            c.c = price

    def trade(self, t: float, price: float | None, size: float, side: str | None) -> None:
        """Add a trade's volume. With a price it also moves the candle; with
        price=None only volume is added (used when the candle's price comes
        from a blended index instead of this exchange)."""
        if price is not None and price > 0:
            self.price(t, price)
        if not self.candles:
            return
        c = self._current(t, self.candles[-1].c)
        size = abs(size or 0.0)
        c.v += size
        if side == "buy":
            c.vb += size
        elif side == "sell":
            c.vs += size

    def closes(self) -> list[float]:
        return [c.c for c in self.candles]

    def recent(self, n: int) -> list[Candle]:
        return list(self.candles)[-n:]
