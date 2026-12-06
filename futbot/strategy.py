"""Entry and exit rules for the futures bot.

Three classic, well-known rule sets. None of them is a proven edge: they are
the baseline to test honestly, not a promise. Each one decides only at a
candle's close, using that candle and earlier ones, so the backtest can't
peek at the future. Orders then fill at the next candle's open.

  trend     EMA crossover (fast over slow = long, under = short).
            Stop: k x ATR. Trails behind the best close since entry.
            Exits on the opposite crossover.
  breakout  Close above the highest high of the last N candles = long
            (below the lowest low = short). Stop: k x ATR, trailing.
            Exits when price closes beyond the shorter opposite channel.
  meanrev   Close far below the lower Bollinger band with RSI very low =
            long (mirror for short). Target: the 20-candle average.
            Stop: k x ATR. Gives up after `max_hold` candles.

Shared filters:
  allow_short   shorts on/off
  skip_hours    UTC hours with no new entries (our Kalshi paper runs were
                weaker in Asian hours, 0-7 UTC; off by default here)
  regime_ema    only long above / short below this long EMA (0 = off)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .data import Bar


# ----------------------------------------------------------------- indicators

def ema(values: list[float], n: int) -> list[float]:
    out, k, e = [], 2 / (n + 1), None
    for v in values:
        e = v if e is None else e + k * (v - e)
        out.append(e)
    return out


def atr(bars: list[Bar], n: int = 14) -> list[float]:
    out, a, prev = [], None, None
    for b in bars:
        tr = b.h - b.l if prev is None else max(b.h - b.l, abs(b.h - prev), abs(b.l - prev))
        a = tr if a is None else a + (tr - a) / n
        out.append(a)
        prev = b.c
    return out


def rsi(values: list[float], n: int = 14) -> list[float]:
    out, up, dn = [50.0], 0.0, 0.0
    for i in range(1, len(values)):
        d = values[i] - values[i - 1]
        up += (max(d, 0) - up) / n
        dn += (max(-d, 0) - dn) / n
        out.append(100.0 if dn == 0 else 100 - 100 / (1 + up / dn))
    return out


def rolling(values: list[float], n: int, fn) -> list[float | None]:
    return [None if i + 1 < n else fn(values[i + 1 - n:i + 1]) for i in range(len(values))]


def sma_std(values: list[float], n: int) -> tuple[list, list]:
    m, s = [], []
    for i in range(len(values)):
        if i + 1 < n:
            m.append(None), s.append(None)
            continue
        w = values[i + 1 - n:i + 1]
        mu = sum(w) / n
        m.append(mu)
        s.append(math.sqrt(sum((x - mu) ** 2 for x in w) / n))
    return m, s


# ----------------------------------------------------------------- types

@dataclass
class Signal:
    side: int               # +1 long, -1 short
    stop: float
    target: float | None = None
    reason: str = ""


@dataclass
class OpenTrade:
    """What the strategy needs to know about a position it is managing."""
    side: int
    entry: float
    stop: float
    entry_index: int
    target: float | None = None
    best: float = 0.0       # best close since entry (highest for long, lowest for short)


@dataclass
class Params:
    kind: str = "trend"
    fast: int = 20
    slow: int = 50
    channel: int = 48
    exit_channel: int = 24
    atr_n: int = 14
    stop_atr: float = 2.5
    trail_atr: float = 3.0
    bb_n: int = 20
    bb_k: float = 2.5
    rsi_n: int = 14
    rsi_low: float = 25.0
    rsi_high: float = 75.0
    max_hold: int = 24
    allow_short: bool = True
    skip_hours: list = field(default_factory=list)
    regime_ema: int = 0

    @classmethod
    def from_dict(cls, d: dict | None) -> "Params":
        base = cls()
        return cls(**{k: v for k, v in (d or {}).items() if hasattr(base, k)})


class Strategy:
    def __init__(self, p: Params):
        if p.kind not in ("trend", "breakout", "meanrev"):
            raise ValueError(f"unknown strategy kind {p.kind}")
        self.p = p
        self.ind: dict[str, list] = {}

    @property
    def warmup(self) -> int:
        p = self.p
        need = {"trend": p.slow, "breakout": p.channel, "meanrev": p.bb_n}[p.kind]
        return max(need, p.atr_n, p.regime_ema, 20) + 2

    def prepare(self, bars: list[Bar]) -> None:
        """Compute indicators for the whole list (call again when bars grow)."""
        p, c = self.p, [b.c for b in bars]
        self.ind = {"close": c, "atr": atr(bars, p.atr_n), "t": [b.t for b in bars]}
        if p.kind == "trend":
            self.ind["fast"], self.ind["slow"] = ema(c, p.fast), ema(c, p.slow)
        elif p.kind == "breakout":
            highs, lows = [b.h for b in bars], [b.l for b in bars]
            self.ind["hi"] = rolling(highs, p.channel, max)
            self.ind["lo"] = rolling(lows, p.channel, min)
            self.ind["xhi"] = rolling(highs, p.exit_channel, max)
            self.ind["xlo"] = rolling(lows, p.exit_channel, min)
        else:
            self.ind["mid"], self.ind["sd"] = sma_std(c, p.bb_n)
            self.ind["rsi"] = rsi(c, p.rsi_n)
        if p.regime_ema:
            self.ind["regime"] = ema(c, p.regime_ema)

    # ------------------------------------------------------------- decisions
    def _allowed(self, i: int, side: int) -> bool:
        p = self.p
        if side < 0 and not p.allow_short:
            return False
        if p.skip_hours and (self.ind["t"][i] // 3600) % 24 in p.skip_hours:
            return False
        if p.regime_ema:
            r, c = self.ind["regime"][i], self.ind["close"][i]
            if (side > 0 and c < r) or (side < 0 and c > r):
                return False
        return True

    def entry(self, i: int) -> Signal | None:
        if i < self.warmup:
            return None
        p, ind = self.p, self.ind
        c, a = ind["close"][i], ind["atr"][i]
        side, target, why = 0, None, ""
        if p.kind == "trend":
            f0, s0, f1, s1 = ind["fast"][i - 1], ind["slow"][i - 1], ind["fast"][i], ind["slow"][i]
            if f0 <= s0 and f1 > s1:
                side, why = 1, f"EMA{p.fast} crossed above EMA{p.slow}"
            elif f0 >= s0 and f1 < s1:
                side, why = -1, f"EMA{p.fast} crossed below EMA{p.slow}"
        elif p.kind == "breakout":
            hi, lo = ind["hi"][i - 1], ind["lo"][i - 1]
            if hi is not None and c > hi:
                side, why = 1, f"close above {p.channel}-bar high"
            elif lo is not None and c < lo:
                side, why = -1, f"close below {p.channel}-bar low"
        else:
            mid, sd, r = ind["mid"][i], ind["sd"][i], ind["rsi"][i]
            if mid is not None and sd:
                if c < mid - p.bb_k * sd and r < p.rsi_low:
                    side, target, why = 1, mid, f"stretched below band, RSI {r:.0f}"
                elif c > mid + p.bb_k * sd and r > p.rsi_high:
                    side, target, why = -1, mid, f"stretched above band, RSI {r:.0f}"
        if not side or not self._allowed(i, side):
            return None
        return Signal(side=side, stop=c - side * p.stop_atr * a, target=target, reason=why)

    def manage(self, t: OpenTrade, i: int) -> tuple[float, bool, str]:
        """Called at each candle close while a trade is open.
        Returns (new stop, exit now?, reason). The stop only ever tightens."""
        p, ind = self.p, self.ind
        c, a = ind["close"][i], ind["atr"][i]
        t.best = max(t.best, c) if t.side > 0 else (min(t.best, c) if t.best else c)
        stop = t.stop
        if p.kind in ("trend", "breakout") and p.trail_atr > 0:
            trail = t.best - t.side * p.trail_atr * a
            stop = max(stop, trail) if t.side > 0 else min(stop, trail)
        if p.kind == "trend":
            if (t.side > 0 and ind["fast"][i] < ind["slow"][i]) or \
               (t.side < 0 and ind["fast"][i] > ind["slow"][i]):
                return stop, True, "opposite crossover"
        elif p.kind == "breakout":
            xlo, xhi = ind["xlo"][i - 1], ind["xhi"][i - 1]
            if (t.side > 0 and xlo is not None and c < xlo) or \
               (t.side < 0 and xhi is not None and c > xhi):
                return stop, True, "exit channel broken"
        else:
            if i - t.entry_index >= p.max_hold:
                return stop, True, "max hold time"
        return stop, False, ""
