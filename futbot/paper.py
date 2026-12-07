"""Live PAPER trader for the futures bot. It never places a real order.

What it does:
  * Listens to the same exchange websockets as the Kalshi recorder
    (Coinbase, Kraken, Bitstamp, Gemini, ... from config.toml [feeds]) and
    takes the median mid-price of the "index" exchanges as BTC's price.
  * Builds candles of the strategy's timeframe (default 1 hour). At each
    candle close it runs the same strategy and risk rules as the backtest.
  * Checks the stop, profit target, liquidation price, daily loss limit and
    drawdown kill switch on EVERY price update, not just at candle close.
  * Fills are simulated: taker fee + slippage on entries and stops.
  * Writes everything to data/: state (survives restarts), trades
    and an event log.

Safety switches:
  * Create the file data/KILL to close the paper position and stop
    new entries. Delete it to resume.
  * The drawdown kill switch stays on across restarts until you run
    `python -m futbot.paper --reset-kill`.
  * No entries while the price feed is stale.

    python -m futbot.paper            # run
    python -m futbot.report           # how is it doing
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import statistics
import time
from dataclasses import asdict
from pathlib import Path

from .candles import Candle, CandleBuilder
from .config import load_config
from .account import PaperAccount, Position
from .broker import make_broker
from .contract import get_spec
from .data import INTERVAL_SECONDS, Bar, fetch_coinbase, fetch_hyperliquid, resample
from .risk import EntryPlan, RiskConfig, RiskManager, RiskState
from .strategy import OpenTrade, Params, Strategy

log = logging.getLogger("futures.paper")

TF_NAMES = {60: "1m", 300: "5m", 900: "15m", 1800: "30m", 3600: "1h", 14400: "4h", 86400: "1d"}
COINBASE_GRANULARITIES = {60, 300, 900, 3600, 21600, 86400}


class PriceBoard:
    """Latest mid per exchange; the bot's price is the median of fresh ones."""

    def __init__(self, fresh_seconds: float = 10.0):
        self.fresh = fresh_seconds
        self.mids: dict[str, tuple[float, float]] = {}

    def update(self, src: str, t: float, bid, ask) -> None:
        if bid and ask and 0 < bid <= ask:
            self.mids[src] = (t, (bid + ask) / 2)

    def price(self, now: float) -> float | None:
        vals = [m for t, m in self.mids.values() if now - t <= self.fresh]
        return statistics.median(vals) if vals else None


class FuturesPaperBot:
    def __init__(self, cfg: dict, data_dir: Path):
        fc = cfg.get("futures", {})
        self.fc = fc
        self.spec = get_spec(fc.get("contract", "coinbase_us_bip"), fc.get("contract_overrides"))
        self.risk = RiskManager(RiskConfig.from_dict(fc.get("risk")), self.spec)
        self.params = Params.from_dict(fc.get("strategy"))
        self.strategy = Strategy(self.params)
        self.tf = int(fc.get("timeframe_seconds", 3600))
        self.funding_rate = float(fc.get("assumed_funding_per_hour", 0.0000125))
        self.stale = float(fc.get("stale_seconds", 15))
        self.broker = make_broker(fc.get("mode", "paper"), self.spec, self.risk.cfg.slippage)
        self.dir = data_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "paper_state.json"
        self.trades_path = self.dir / "paper_trades.jsonl"
        self.events_path = self.dir / "paper_events.jsonl"
        self.kill_path = self.dir / "KILL"
        self.board = PriceBoard()
        self.candles = CandleBuilder(interval=self.tf, keep=1000)
        self.acct = PaperAccount(self.spec, float(fc.get("start_equity", 10_000)))
        self.last_funding_hour = int(time.time() // 3600)
        self.last_price: float | None = None
        self.last_price_t = 0.0
        self._last_bucket: int | None = None
        self._pending_exit: str | None = None
        self._load()

    # ------------------------------------------------------------ persistence
    def _event(self, kind: str, **kw) -> None:
        rec = {"ts": round(time.time(), 3), "kind": kind, **kw}
        with open(self.events_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        log.info("%s %s", kind, kw)

    def _save(self) -> None:
        st = {"cash": self.acct.cash, "liquidations": self.acct.liquidations,
              "pos": asdict(self.acct.pos) if self.acct.pos else None,
              "risk": asdict(self.risk.state), "saved": time.time()}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=1))
        tmp.replace(self.state_path)

    def _load(self) -> None:
        if not self.state_path.is_file():
            return
        st = json.loads(self.state_path.read_text())
        self.acct.cash = st["cash"]
        self.acct.liquidations = st.get("liquidations", 0)
        if st.get("pos"):
            self.acct.pos = Position(**st["pos"])
        self.risk.state = RiskState(**st["risk"])
        log.info("resumed: cash %.2f, position %s", self.acct.cash, bool(self.acct.pos))

    # ------------------------------------------------------------ warm-up
    def warm_up(self) -> None:
        name = TF_NAMES.get(self.tf)
        if not name:
            return
        days = self.tf * (self.strategy.warmup + 50) / 86400

        def coinbase(name: str, days: float) -> list[Bar]:
            # Coinbase has no 30m or 4h candles (only 1m 5m 15m 1h 6h 1d):
            # build them from the largest size that divides evenly
            if self.tf in COINBASE_GRANULARITIES:
                return fetch_coinbase(name, days)
            base = max((g for g in COINBASE_GRANULARITIES if self.tf % g == 0), default=0)
            if not base:
                raise ValueError(f"Coinbase can't build {name} candles")
            base_name = {v: k for k, v in INTERVAL_SECONDS.items()}[base]
            return resample(fetch_coinbase(base_name, days + self.tf / 86400), self.tf)

        coinbase.__name__ = "fetch_coinbase"
        for fetch in (coinbase, fetch_hyperliquid):
            try:
                bars = fetch(name, days)
                if not bars:
                    raise ValueError("no candles returned")
                break
            except Exception as e:
                log.warning("history from %s failed: %s", fetch.__name__, e)
        else:
            log.warning("no history: the strategy waits %d candles before trading", self.strategy.warmup)
            return
        now_bucket = int(time.time() // self.tf) * self.tf
        for b in bars:
            if b.t < now_bucket:
                self.candles.candles.append(Candle(b.t, b.o, b.h, b.l, b.c, b.v))
        self._event("warmup", candles=len(self.candles.candles))

    # ------------------------------------------------------------ price ticks
    def on_bbo(self, src: str, t: float, bid, ask, role: str) -> None:
        if role and role != "index":
            return
        self.board.update(src, t, bid, ask)
        px = self.board.price(t)
        if px is None:
            return
        self.last_price, self.last_price_t = px, t
        bucket = int(t // self.tf) * self.tf
        if self._last_bucket is not None and bucket != self._last_bucket:
            self._on_candle_close(t)
        self._last_bucket = bucket
        self.candles.price(t, px)
        self._on_tick(t, px)

    def _close(self, px: float, t: float, why: str, **kw) -> None:
        fill = self.broker.exit_fill(self.acct.pos.side, px) if not kw.get("liquidated") and \
            not kw.get("maker") else px
        tr = self.acct.close(fill, t, why, **kw)
        self.risk.on_trade_closed(t, tr.net)
        with open(self.trades_path, "a") as f:
            f.write(json.dumps(tr.as_dict()) + "\n")
        self._event("close", side=tr.side, entry=tr.entry, exit=tr.exit, net=round(tr.net, 2),
                    r=round(tr.r_multiple, 2), reason=why, equity=round(self.acct.cash, 2))
        self._save()

    def _on_tick(self, t: float, px: float) -> None:
        # funding each hour
        h = int(t // 3600)
        while self.last_funding_hour < h:
            self.last_funding_hour += 1
            if self.acct.pos:
                self.acct.charge_funding(self.funding_rate, px)
        p = self.acct.pos
        if p is not None:
            s = p.side
            if (s > 0 and px <= p.liq_price) or (s < 0 and px >= p.liq_price):
                self._close(p.liq_price, t, "LIQUIDATED", liquidated=True)
            elif (s > 0 and px <= p.stop) or (s < 0 and px >= p.stop):
                self._close(px, t, "stop")
            elif p.target is not None and ((s > 0 and px >= p.target) or (s < 0 and px <= p.target)):
                self._close(p.target, t, "target", maker=True)
            elif self._pending_exit:
                self._close(px, t, self._pending_exit)
        self._pending_exit = None
        why = self.risk.must_flatten(t, self.acct.equity(px))
        if not why and self.kill_path.exists():
            why = "KILL file present"
        if why and self.acct.pos is not None:
            self._close(px, t, "risk: " + why)

    # ------------------------------------------------------------ candle close
    def _bars(self) -> list[Bar]:
        return [Bar(c.t, c.o, c.h, c.l, c.c, c.v) for c in self.candles.candles]

    def _on_candle_close(self, t: float) -> None:
        bars = self._bars()
        if len(bars) < 2:
            return
        self.strategy.prepare(bars)
        i = len(bars) - 1
        c = bars[-1]
        self._event("candle", t=c.t, o=c.o, h=c.h, l=c.l, c=c.c,
                    equity=round(self.acct.equity(c.c), 2), pos=self.acct.pos.side if self.acct.pos else 0)
        p = self.acct.pos
        exited_side = 0
        if p is not None:
            ot = OpenTrade(p.side, p.entry, p.stop, p.entry_index, p.target, p.best)
            # entry_index is stored as a candle time in paper mode
            ot.entry_index = i - int((c.t - p.entry_index) // self.tf)
            new_stop, exit_now, why = self.strategy.manage(ot, i)
            p.best = ot.best
            if (p.side > 0 and p.liq_price < new_stop) or (p.side < 0 and p.liq_price > new_stop):
                if new_stop != p.stop:
                    self._event("stop_moved", old=round(p.stop, 2), new=round(new_stop, 2))
                p.stop = new_stop
            if not exit_now:
                self._save()
                return
            # exit now at the current price, then fall through to the entry
            # check: the signal that ends a trade can start one the other way
            if self.last_price is None:
                self._pending_exit = why
                self._save()
                return
            exited_side = p.side
            self._close(self.last_price, t, why)
        else:
            self._save()   # keeps the risk state (peak, day start) current
        if self.kill_path.exists():
            return
        if self.last_price is None or t - self.last_price_t > self.stale:
            self._event("skip", reason="stale price")
            return
        sig = self.strategy.entry(i)
        if sig is None or sig.side == exited_side:
            return
        fill = self.broker.entry_fill(sig.side, self.last_price)
        plan = self.risk.plan_entry(t, self.acct.equity(), sig.side, fill, sig.stop)
        if not isinstance(plan, EntryPlan):
            self._event("refused", side=sig.side, reason=plan, signal=sig.reason)
            return
        self.broker.place_entry(plan)   # paper: no-op; live: refused unless approved
        self.acct.open(plan, fill, t, index=int(bars[-1].t) + self.tf, target=sig.target,
                       reason=sig.reason)
        self._event("open", side=plan.side, qty=plan.qty, entry=round(fill, 2),
                    stop=round(plan.stop, 2), liq=round(plan.liq_price, 2),
                    margin=round(plan.margin, 2), leverage=round(plan.leverage, 2),
                    risk_usd=round(plan.risk_usd, 2), why=sig.reason)
        self._save()


class _Writer:
    """Stands in for storage.Writer: feeds call write(rec)."""

    def __init__(self, bot: FuturesPaperBot):
        self.bot = bot

    def write(self, rec: dict) -> None:
        if rec.get("kind") == "bbo":
            try:
                self.bot.on_bbo(rec.get("src", ""), rec.get("ts", time.time_ns()) / 1e9,
                                rec.get("bid"), rec.get("ask"), rec.get("role", "index"))
            except Exception:
                log.exception("futures paper: bad tick")


async def run(cfg: dict) -> None:
    import aiohttp
    from .feeds.exchanges import FEED_CLASSES
    data_dir = Path(cfg.get("futures", {}).get("data_dir", "data"))
    bot = FuturesPaperBot(cfg, data_dir)
    await asyncio.to_thread(bot.warm_up)
    writer = _Writer(bot)
    async with aiohttp.ClientSession() as session:
        feeds = [FEED_CLASSES[n](writer, fc["url"], symbol=fc["symbol"], role=fc.get("role", ""),
                                 stale_seconds=fc.get("stale_seconds", 30), store_raw=False,
                                 session=session)
                 for n, fc in cfg.get("feeds", {}).items()
                 if fc.get("enabled") and n in FEED_CLASSES and fc.get("role") == "index"]
        bot._event("start", mode="paper", feeds=[f.name for f in feeds], contract=bot.spec.name,
                   strategy=bot.params.kind, timeframe=bot.tf, max_leverage=bot.risk.cfg.max_leverage)
        await asyncio.gather(*(f.run() for f in feeds))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--reset-kill", action="store_true", help="clear the drawdown kill switch")
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    logging.basicConfig(level=cfg.get("logging", {}).get("level", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.reset_kill:
        bot = FuturesPaperBot(cfg, Path(cfg.get("futures", {}).get("data_dir", "data")))
        bot.risk.reset_kill_switch()
        bot._save()
        print("kill switch cleared")
        return
    asyncio.run(run(cfg))


if __name__ == "__main__":
    main()
