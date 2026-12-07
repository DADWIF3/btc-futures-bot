"""Backtest the futures bot on historical candles, with the same risk rules
and paper account the live paper trader uses.

Fill rules (chosen to flatter the bot as little as possible):
  * Decisions are made at a candle's close; orders fill at the NEXT candle's
    open, plus slippage against us.
  * Stops fill at the stop price plus slippage. If a candle opens past the
    stop, the fill is the open (worse). If it opens past liquidation, the
    position is liquidated and the whole margin is lost.
  * If a candle touches both the stop and the profit target, we assume the
    stop was hit first.
  * Taker fees on every entry and stop exit; targets fill as maker orders.
  * Funding is charged every hour from a funding file, or a flat assumed
    rate (longs pay) when there is none.

Honest-test tools:
  --periods 3      splits the result into equal time periods; a strategy
                   that only works in one period is luck, not an edge.
  --walk-forward   picks the best settings on the first 2/3 of the data and
                   reports how those settings did on the last 1/3, which
                   they never saw.
  --rolling        the same, repeated: re-picks the settings every
                   --test-bars candles on the --train-bars before them, so
                   every test window is unseen and there are many of them.

    python -m futbot.backtest --bars data/hl_1h.csv --kind trend
    python -m futbot.backtest --bars data/hl_1h.csv --walk-forward
    python -m futbot.backtest --bars data/hl_4h.csv --kind all --rolling
    python -m futbot.backtest --bars data/hl_4h.csv --compare

Settings come from config.toml (or --config); flags override them.
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import re
import time
from dataclasses import dataclass, field

from .account import ClosedTrade, PaperAccount
from .config import load_config
from .contract import ContractSpec, get_spec
from .data import Bar, load_bars, load_funding
from .risk import EntryPlan, RiskConfig, RiskManager
from .strategy import OpenTrade, Params, Strategy

DEFAULT_FUNDING_PER_HOUR = 0.0000125   # 0.00125%/h, about 11%/yr, longs pay


@dataclass
class Result:
    params: dict
    start_equity: float
    end_equity: float
    trades: list[ClosedTrade]
    equity_curve: list[tuple[int, float]]
    liquidations: int
    halts: list[str]
    refused: dict[str, int]
    buy_hold: float
    first_t: int
    last_t: int

    @property
    def ret(self) -> float:
        return self.end_equity / self.start_equity - 1

    @property
    def max_dd(self) -> float:
        peak, dd = 0.0, 0.0
        for _, e in self.equity_curve:
            peak = max(peak, e)
            if peak > 0:
                dd = max(dd, 1 - e / peak)
        return dd

    def summary(self) -> dict:
        n = len(self.trades)
        wins = [t for t in self.trades if t.net > 0]
        gw = sum(t.net for t in wins)
        gl = -sum(t.net for t in self.trades if t.net <= 0)
        return {
            "from": time.strftime("%Y-%m-%d", time.gmtime(self.first_t)),
            "to": time.strftime("%Y-%m-%d", time.gmtime(self.last_t)),
            "trades": n,
            "win_rate": round(len(wins) / n, 3) if n else None,
            "return_pct": round(100 * self.ret, 2),
            "buy_hold_1x_pct": round(100 * self.buy_hold, 2),
            "max_drawdown_pct": round(100 * self.max_dd, 2),
            "profit_factor": round(gw / gl, 2) if gl > 0 else None,
            "avg_R": round(sum(t.r_multiple for t in self.trades) / n, 3) if n else None,
            "fees": round(sum(t.fees for t in self.trades), 2),
            "funding": round(sum(t.funding for t in self.trades), 2),
            "avg_leverage": round(sum(t.leverage for t in self.trades) / n, 2) if n else None,
            "max_leverage": round(max((t.leverage for t in self.trades), default=0), 2),
            "liquidations": self.liquidations,
            "risk_halts": len(self.halts),
        }


def run_backtest(bars: list[Bar], params: Params, spec: ContractSpec, risk_cfg: RiskConfig,
                 start_equity: float = 10_000.0, funding: dict[int, float] | None = None,
                 default_funding: float = DEFAULT_FUNDING_PER_HOUR, trade_from: int = 0) -> Result:
    """trade_from: no entries fill before this time (the candles before it
    only warm up the indicators)."""
    strat = Strategy(params)
    strat.prepare(bars)
    risk = RiskManager(risk_cfg, spec)
    acct = PaperAccount(spec, start_equity)
    slip = risk_cfg.slippage
    pending_entry = None
    pending_exit: str | None = None
    curve: list[tuple[int, float]] = []
    halts: list[str] = []
    refused: dict[str, int] = {}
    last_funding_hour = bars[0].t // 3600 if bars else 0
    flat_until_day = -1

    def stop_out(b: Bar) -> bool:
        p = acct.pos
        if p is None:
            return False
        s = p.side
        worst = b.l if s > 0 else b.h
        # gap through liquidation at the open, or a stop beyond liquidation
        if (s > 0 and b.o <= p.liq_price) or (s < 0 and b.o >= p.liq_price):
            _close(p.liq_price, b.t, "LIQUIDATED", liquidated=True)
            return True
        if (s > 0 and b.o <= p.stop) or (s < 0 and b.o >= p.stop):
            _close(b.o * (1 - s * slip), b.t, "stop (gapped)")
            return True
        if (s > 0 and worst <= p.stop) or (s < 0 and worst >= p.stop):
            fill = p.stop * (1 - s * slip)
            if (s > 0 and fill <= p.liq_price) or (s < 0 and fill >= p.liq_price):
                _close(p.liq_price, b.t, "LIQUIDATED", liquidated=True)
            else:
                _close(fill, b.t, "stop")
            return True
        if p.target is not None:
            best = b.h if s > 0 else b.l
            if (s > 0 and best >= p.target) or (s < 0 and best <= p.target):
                _close(p.target, b.t, "target", maker=True)
                return True
        return False

    def _close(price: float, ts: float, why: str, **kw) -> None:
        tr = acct.close(price, ts, why, **kw)
        risk.on_trade_closed(ts, tr.net)

    for i, b in enumerate(bars):
        # 0) funding for every hour boundary crossed during the previous
        #    candle, charged before this open's fills: a position opened at
        #    this open didn't hold those hours, one closed at it did
        h = b.t // 3600
        while last_funding_hour < h:
            last_funding_hour += 1
            if acct.pos is not None:
                rate = (funding or {}).get(last_funding_hour * 3600, default_funding if not funding else 0.0)
                acct.charge_funding(rate, b.o)
        # 1) orders decided at the previous close fill at this open
        if pending_exit and acct.pos is not None:
            _close(b.o * (1 - acct.pos.side * slip), b.t, pending_exit)
        pending_exit = None
        if pending_entry is not None and acct.pos is None:
            sig = pending_entry
            fill = b.o * (1 + sig.side * slip)
            plan = risk.plan_entry(b.t, acct.equity(), sig.side, fill, sig.stop)
            if isinstance(plan, EntryPlan):
                acct.open(plan, fill, b.t, index=i, target=sig.target, reason=sig.reason)
            else:
                key = re.sub(r"\s*\(.*\)$", "", plan)   # group "stop too wide (7.1%)" etc.
                refused[key] = refused.get(key, 0) + 1
        pending_entry = None
        # 3) stops / liquidation / targets inside this candle
        stop_out(b)
        # 4) risk checks on the close
        reason = risk.must_flatten(b.t, acct.equity(b.c))
        if reason:
            if acct.pos is not None:
                _close(b.c * (1 - acct.pos.side * slip), b.t, "risk: " + reason)
            if not halts or halts[-1] != reason:
                halts.append(reason)
        # 5) strategy at the close
        if acct.pos is not None:
            p = acct.pos
            ot = OpenTrade(p.side, p.entry, p.stop, p.entry_index, p.target, p.best)
            new_stop, exit_now, why = strat.manage(ot, i)
            p.best = ot.best
            # never move the stop to where liquidation would come first
            if (p.side > 0 and new_stop > p.liq_price) or (p.side < 0 and new_stop < p.liq_price):
                p.stop = new_stop
            if exit_now:
                pending_exit = why
                # an exit signal can be an entry signal the other way (the
                # trend crossover that ends a long starts a short): without
                # this the reverse trade is never taken
                if i + 1 < len(bars) and bars[i + 1].t >= trade_from:
                    sig = strat.entry(i)
                    if sig is not None and sig.side != p.side:
                        pending_entry = sig
        elif i + 1 < len(bars) and not reason and bars[i + 1].t >= trade_from:
            pending_entry = strat.entry(i)
        curve.append((b.t, acct.equity(b.c)))
    if acct.pos is not None and bars:
        _close(bars[-1].c, bars[-1].t, "end of data")
        curve.append((bars[-1].t, acct.equity()))
    bh = bars[-1].c / bars[0].o - 1 if bars else 0.0
    return Result(params=params.__dict__, start_equity=start_equity, end_equity=acct.equity(),
                  trades=acct.trades, equity_curve=curve, liquidations=acct.liquidations,
                  halts=halts, refused=refused, buy_hold=bh,
                  first_t=bars[0].t if bars else 0, last_t=bars[-1].t if bars else 0)


def split(bars: list[Bar], n: int) -> list[list[Bar]]:
    k = len(bars) // n
    return [bars[j * k:(j + 1) * k if j < n - 1 else len(bars)] for j in range(n)]


GRID = {
    "trend": {"fast": [10, 20, 30], "slow": [50, 100], "stop_atr": [2.0, 3.0], "trail_atr": [3.0, 5.0]},
    "breakout": {"channel": [24, 48, 96], "exit_channel": [12, 24], "stop_atr": [2.0, 3.0], "trail_atr": [3.0, 5.0]},
    "combo": {"channel": [24, 48], "exit_channel": [12, 24], "slow": [50, 100], "stop_atr": [2.0, 3.0],
              "trail_atr": [5.0]},
    "meanrev": {"bb_k": [2.0, 2.5, 3.0], "rsi_low": [20, 30], "stop_atr": [1.5, 2.5], "max_hold": [12, 24]},
}

# Strategy variants for --compare. Each one gets the same rolling
# walk-forward: settings re-picked from its own grid on past data only.
VARIANTS = {
    "trend": ("trend", {}),
    "trend + chop filter": ("trend", {"er_n": [30], "min_er": [0.2, 0.3]}),
    "trend + 200-candle EMA filter": ("trend", {"regime_ema": [200]}),
    "breakout": ("breakout", {}),
    "breakout + chop filter": ("breakout", {"er_n": [30], "min_er": [0.2, 0.3]}),
    "combo (breakout + trend)": ("combo", {}),
    "combo + chop filter": ("combo", {"er_n": [30], "min_er": [0.2, 0.3]}),
    "meanrev": ("meanrev", {}),
}


def _grid_for(kind: str, extra: dict | None = None) -> dict:
    return dict(GRID[kind], **(extra or {}))


def walk_forward(bars, base: Params, spec, risk_cfg, equity, funding, min_trades=8):
    cut = len(bars) * 2 // 3
    train, test = bars[:cut], bars[cut - 200:]   # 200 bars of warm-up for the test
    rows = []
    for kind in ([base.kind] if base.kind != "all" else list(GRID)):
        g = GRID[kind]
        for combo in itertools.product(*g.values()):
            d = dict(base.__dict__, kind=kind, **dict(zip(g.keys(), combo)))
            p = Params.from_dict(d)
            if kind == "trend" and p.fast >= p.slow:
                continue
            r = run_backtest(train, p, spec, risk_cfg, equity, funding)
            if len(r.trades) >= min_trades:
                rows.append((r.ret, p, r))
    rows.sort(key=lambda x: x[0], reverse=True)
    if not rows:
        return None
    best_ret, best_p, best_r = rows[0]
    test_r = run_backtest(test, best_p, spec, risk_cfg, equity, funding)
    # drop trades from the warm-up stretch
    t0 = bars[cut].t
    test_r.trades = [t for t in test_r.trades if t.opened_ts >= t0]
    return {"tried": len(rows), "best_params": {k: v for k, v in best_p.__dict__.items()
                                                 if k in GRID[best_p.kind] or k == "kind"},
            "train": best_r.summary(), "test_unseen": dict(_summ_from(test_r, t0, bars[-1]),
                buy_hold_1x_pct=round(100 * (bars[-1].c / bars[cut].o - 1), 2))}


def _best_on(train, base: Params, spec, risk_cfg, equity, funding, min_trades, grids=None):
    rows = []
    grids = grids or {k: GRID[k] for k in ([base.kind] if base.kind != "all" else list(GRID))}
    for kind, g in grids.items():
        for combo in itertools.product(*g.values()):
            p = Params.from_dict(dict(base.__dict__, kind=kind, **dict(zip(g.keys(), combo))))
            if kind == "trend" and p.fast >= p.slow:
                continue
            r = run_backtest(train, p, spec, risk_cfg, equity, funding)
            if len(r.trades) >= min_trades:
                rows.append((r.ret, p))
    rows.sort(key=lambda x: x[0], reverse=True)
    return rows[0][1] if rows else None


def rolling_walk_forward(bars, base: Params, spec, risk_cfg, equity, funding,
                         train_bars: int = 1500, test_bars: int = 300, min_trades: int = 6,
                         warmup: int = 250, grids: dict | None = None) -> dict:
    """Walk forward in steps: pick the best settings on `train_bars`, trade
    them on the next `test_bars` they never saw, slide forward by
    `test_bars`, repeat. Every test window is out of sample, so the
    combined result is far more honest than one 2/3 - 1/3 split."""
    windows, growth, all_trades = [], 1.0, []
    start = train_bars
    while start + test_bars // 2 <= len(bars):
        train = bars[start - train_bars:start]
        end = min(start + test_bars, len(bars))
        best = _best_on(train, base, spec, risk_cfg, equity, funding, min_trades, grids)
        if best is None:
            windows.append({"from": time.strftime("%Y-%m-%d", time.gmtime(bars[start].t)),
                            "skipped": "no settings had enough trades"})
            start += test_bars
            continue
        t0 = bars[start].t
        r = run_backtest(bars[max(0, start - warmup):end], best, spec, risk_cfg, equity, funding,
                         trade_from=t0)
        r.trades = [t for t in r.trades if t.opened_ts >= t0]
        eq0 = next((e for t, e in r.equity_curve if t >= t0), r.start_equity)
        ret = r.end_equity / eq0 - 1
        growth *= 1 + ret
        all_trades += r.trades
        windows.append({"from": time.strftime("%Y-%m-%d", time.gmtime(t0)),
                        "to": time.strftime("%Y-%m-%d", time.gmtime(bars[end - 1].t)),
                        "params": {k: v for k, v in best.__dict__.items()
                                   if k in (grids or GRID)[best.kind] or k == "kind"},
                        "trades": len(r.trades), "return_pct": round(100 * ret, 2),
                        "buy_hold_1x_pct": round(100 * (bars[end - 1].c / bars[start].o - 1), 2)})
        start += test_bars
    n = len(all_trades)
    wins = [t for t in all_trades if t.net > 0]
    gl = -sum(t.net for t in all_trades if t.net <= 0)
    tested = [w for w in windows if "return_pct" in w]
    return {"windows": windows,
            "combined_out_of_sample": {
                "windows": len(tested),
                "positive_windows": sum(1 for w in tested if w["return_pct"] > 0),
                "trades": n,
                "return_pct": round(100 * (growth - 1), 2),
                "win_rate": round(len(wins) / n, 3) if n else None,
                "profit_factor": round(sum(t.net for t in wins) / gl, 2) if gl > 0 else None,
                "avg_R": round(sum(t.r_multiple for t in all_trades) / n, 3) if n else None,
                "liquidations": sum(1 for t in all_trades if t.exit_reason == "LIQUIDATED")}}


def compare(bars, base: Params, spec, risk_cfg, equity, funding, train_bars=1500,
            test_bars=300) -> list[dict]:
    """Rolling walk-forward for every variant, ranked by combined unseen
    return. Each variant only ever trades settings picked on earlier data."""
    rows = []
    for name, (kind, extra) in VARIANTS.items():
        b = Params.from_dict(dict(base.__dict__, kind=kind, er_n=0, regime_ema=0))
        r = rolling_walk_forward(bars, b, spec, risk_cfg, equity, funding, train_bars, test_bars,
                                 grids={kind: _grid_for(kind, extra)})
        c = r["combined_out_of_sample"]
        rows.append(dict(variant=name, **c))
    rows.sort(key=lambda x: x["return_pct"], reverse=True)
    return rows


def _summ_from(r: Result, t0: int, last: Bar) -> dict:
    eq0 = next((e for t, e in r.equity_curve if t >= t0), r.start_equity)
    s = r.summary()
    s["from"] = time.strftime("%Y-%m-%d", time.gmtime(t0))
    s["return_pct"] = round(100 * (r.end_equity / eq0 - 1), 2)
    s["trades"] = len(r.trades)
    s["buy_hold_1x_pct"] = None   # filled in by the caller
    return s


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bars", required=True, help="candle CSV from futbot.data")
    ap.add_argument("--funding", help="funding CSV (optional)")
    ap.add_argument("--config", help="settings file (default: config.toml). Strategy, risk and "
                    "contract come from it unless a flag below overrides them")
    ap.add_argument("--kind", help="trend, breakout, meanrev or all (default: from config)")
    ap.add_argument("--contract")
    ap.add_argument("--taker-fee", type=float)
    ap.add_argument("--equity", type=float)
    ap.add_argument("--max-leverage", type=float)
    ap.add_argument("--risk", type=float, help="fraction of equity risked per trade")
    ap.add_argument("--long-only", action="store_true")
    ap.add_argument("--skip-hours", default="", help="UTC hours with no entries, e.g. 0-7")
    ap.add_argument("--periods", type=int, default=3)
    ap.add_argument("--walk-forward", action="store_true", help="one split: best of the grid on "
                    "the first 2/3, run on the last 1/3")
    ap.add_argument("--rolling", action="store_true", help="rolling walk-forward: re-pick the "
                    "settings every --test-bars candles on the previous --train-bars")
    ap.add_argument("--compare", action="store_true", help="rolling walk-forward for every "
                    "strategy variant (filters, combo, ...), ranked on unseen data")
    ap.add_argument("--best-now", metavar="VARIANT", help="pick settings for one --compare "
                    "variant on the latest --train-bars candles (what the rolling test would "
                    "trade next) and print them as a [futures.strategy] block")
    ap.add_argument("--train-bars", type=int, default=1500)
    ap.add_argument("--test-bars", type=int, default=300)
    ap.add_argument("--trades", action="store_true", help="print every trade")
    a = ap.parse_args(argv)

    fc = load_config(a.config).get("futures", {})
    bars = load_bars(a.bars)
    funding = load_funding(a.funding) if a.funding else None
    spec = get_spec(a.contract or fc.get("contract", "coinbase_us_bip"),
                    dict(fc.get("contract_overrides") or {}, taker_fee=a.taker_fee))
    risk_d = dict(fc.get("risk") or {})
    if a.max_leverage is not None:
        risk_d["max_leverage"] = a.max_leverage
    if a.risk is not None:
        risk_d["risk_per_trade"] = a.risk
    rc = RiskConfig.from_dict(risk_d)
    equity = a.equity if a.equity is not None else float(fc.get("start_equity", 10_000))
    strat_d = dict(fc.get("strategy") or {})
    if a.kind:
        strat_d["kind"] = a.kind
    if a.long_only:
        strat_d["allow_short"] = False
    if a.skip_hours:
        lo, _, hi = a.skip_hours.partition("-")
        strat_d["skip_hours"] = list(range(int(lo), int(hi or lo) + 1))
    base = Params.from_dict(strat_d)
    print(f"# settings: {base.__dict__}  risk: {rc.__dict__}  contract: {spec.name}")

    if a.best_now:
        if a.best_now not in VARIANTS:
            raise SystemExit(f"unknown variant; choose from: {', '.join(VARIANTS)}")
        kind, extra = VARIANTS[a.best_now]
        b = Params.from_dict(dict(base.__dict__, kind=kind, er_n=0, regime_ema=0))
        g = _grid_for(kind, extra)
        best = _best_on(bars[-a.train_bars:], b, spec, rc, equity, funding, 6, {kind: g})
        if best is None:
            raise SystemExit("no settings made enough trades on the latest candles")
        print("[futures.strategy]")
        print(f'kind = "{kind}"')
        for k in g:
            print(f"{k} = {getattr(best, k)!r}")
        return
    if a.compare:
        rows = compare(bars, base, spec, rc, equity, funding, a.train_bars, a.test_bars)
        cols = ["variant", "windows", "positive_windows", "trades", "return_pct", "win_rate",
                "profit_factor", "avg_R", "liquidations"]
        print("\t".join(cols))
        for r in rows:
            print("\t".join(str(r.get(k)) for k in cols))
        return
    if a.rolling:
        print(json.dumps(rolling_walk_forward(bars, base, spec, rc, equity, funding,
                                              a.train_bars, a.test_bars), indent=2))
        return
    if a.walk_forward:
        print(json.dumps(walk_forward(bars, base, spec, rc, equity, funding), indent=2))
        return
    kinds = list(GRID) if base.kind == "all" else [base.kind]
    for kind in kinds:
        p = Params.from_dict(dict(strat_d, kind=kind))
        r = run_backtest(bars, p, spec, rc, equity, funding)
        print(f"== {kind} (whole period)")
        print(json.dumps(r.summary()))
        if r.refused:
            print("   refused entries:", r.refused)
        for j, part in enumerate(split(bars, a.periods)):
            pr = run_backtest(part, p, spec, rc, equity, funding)
            print(f"   period {j + 1}:", json.dumps({k: pr.summary()[k] for k in
                  ("from", "to", "trades", "return_pct", "buy_hold_1x_pct", "max_drawdown_pct")}))
        if a.trades:
            for t in r.trades:
                print("   ", time.strftime("%m-%d %H:%M", time.gmtime(t.opened_ts)),
                      "LONG " if t.side > 0 else "SHORT", f"{t.entry:.0f}->{t.exit:.0f}",
                      f"net {t.net:+.2f} R {t.r_multiple:+.2f} lev {t.leverage:.1f}x", t.exit_reason)


if __name__ == "__main__":
    main()
