"""Historical BTC candles and funding rates for the futures backtest.

Sources (public, no key):
  * hyperliquid  candles + hourly funding. Keeps only the most recent 5,000
                 candles per interval (5m ~ 17 days, 15m ~ 52 days, 1h ~ 7 months).
  * coinbase     spot candles from Coinbase Exchange, any range, 300 per request.
                 Coinbase's US perp-style futures track Coinbase spot closely,
                 so this is the closest free history for the exchange we target.

Files are CSV: t,o,h,l,c,v  (t = candle start, seconds since 1970, UTC).
Funding CSV: t,rate  (rate per hour, e.g. 0.0000125 = 0.00125%/h).

    python -m futbot.data --source hyperliquid --interval 1h --out data/hl_1h.csv
    python -m futbot.data --source hyperliquid --funding --out data/hl_funding.csv
    python -m futbot.data --source coinbase --interval 1h --days 365 --out data/cb_1h.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

INTERVAL_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}


@dataclass
class Bar:
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float = 0.0


def _post(url: str, body: dict, tries: int = 6) -> object:
    for i in range(tries):
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code != 429 or i == tries - 1:
                raise
            time.sleep(2 ** i)   # rate limited: back off and retry


def _get(url: str) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": "btcbot-futures/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def fetch_hyperliquid(interval: str, days: float | None = None) -> list[Bar]:
    step = INTERVAL_SECONDS[interval]
    end = int(time.time() * 1000)
    start = end - int((days or 5000 * step / 86400) * 86400 * 1000)
    out: dict[int, Bar] = {}
    cur = start
    while cur < end:
        rows = _post("https://api.hyperliquid.xyz/info", {
            "type": "candleSnapshot",
            "req": {"coin": "BTC", "interval": interval, "startTime": cur, "endTime": end}})
        if not rows:
            break
        for r in rows:
            t = int(r["t"]) // 1000
            out[t] = Bar(t, float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]), float(r["v"]))
        last = int(rows[-1]["t"])
        if last + step * 1000 <= cur:
            break
        cur = last + step * 1000
        time.sleep(0.2)
    return [out[k] for k in sorted(out)]


def fetch_hyperliquid_funding(days: float = 200) -> list[tuple[int, float]]:
    end = int(time.time() * 1000)
    cur = end - int(days * 86400 * 1000)
    out: dict[int, float] = {}
    while cur < end:
        rows = _post("https://api.hyperliquid.xyz/info",
                     {"type": "fundingHistory", "coin": "BTC", "startTime": cur, "endTime": end})
        if not rows:
            break
        for r in rows:
            out[int(r["time"]) // 1000] = float(r["fundingRate"])
        nxt = int(rows[-1]["time"]) + 1
        if nxt <= cur:
            break
        cur = nxt
        time.sleep(1.0)
    return sorted(out.items())


def fetch_coinbase(interval: str, days: float) -> list[Bar]:
    step = INTERVAL_SECONDS[interval]
    end = int(time.time()) // step * step
    start = end - int(days * 86400)
    out: dict[int, Bar] = {}
    cur = start
    while cur < end:
        stop = min(end, cur + 300 * step)
        url = (f"https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity={step}"
               f"&start={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(cur))}"
               f"&end={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(stop))}")
        for r in _get(url):   # [time, low, high, open, close, volume]
            out[int(r[0])] = Bar(int(r[0]), float(r[3]), float(r[2]), float(r[1]), float(r[4]), float(r[5]))
        cur = stop
        time.sleep(0.35)
    return [out[k] for k in sorted(out)]


def save_bars(path: str | Path, bars: list[Bar]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t", "o", "h", "l", "c", "v"])
        for b in bars:
            w.writerow([b.t, b.o, b.h, b.l, b.c, b.v])


def load_bars(path: str | Path) -> list[Bar]:
    with open(path) as f:
        return [Bar(int(r["t"]), float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]),
                    float(r.get("v") or 0)) for r in csv.DictReader(f)]


def save_funding(path: str | Path, rows: list[tuple[int, float]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t", "rate"])
        w.writerows(rows)


def load_funding(path: str | Path) -> dict[int, float]:
    with open(path) as f:
        return {int(r["t"]) // 3600 * 3600: float(r["rate"]) for r in csv.DictReader(f)}


def resample(bars: list[Bar], step: int) -> list[Bar]:
    """Combine small candles into bigger ones (e.g. 5m -> 1h)."""
    out: list[Bar] = []
    for b in bars:
        k = b.t // step * step
        if out and out[-1].t == k:
            o = out[-1]
            o.h, o.l, o.c, o.v = max(o.h, b.h), min(o.l, b.l), b.c, o.v + b.v
        else:
            out.append(Bar(k, b.o, b.h, b.l, b.c, b.v))
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", choices=["hyperliquid", "coinbase"], default="hyperliquid")
    ap.add_argument("--interval", default="1h", choices=list(INTERVAL_SECONDS))
    ap.add_argument("--days", type=float, default=None)
    ap.add_argument("--funding", action="store_true", help="fetch funding rates instead of candles")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if a.funding:
        rows = fetch_hyperliquid_funding(a.days or 200)
        save_funding(a.out, rows)
        print(f"{len(rows)} funding rows -> {a.out}")
        return
    if a.source == "hyperliquid":
        bars = fetch_hyperliquid(a.interval, a.days)
    else:
        bars = fetch_coinbase(a.interval, a.days or 365)
    save_bars(a.out, bars)
    if bars:
        print(f"{len(bars)} bars {time.strftime('%Y-%m-%d', time.gmtime(bars[0].t))} .. "
              f"{time.strftime('%Y-%m-%d', time.gmtime(bars[-1].t))} -> {a.out}")


if __name__ == "__main__":
    main()
