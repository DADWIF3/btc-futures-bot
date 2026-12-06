import math

import pytest

from futbot.account import PaperAccount
from futbot.backtest import run_backtest
from futbot.broker import LiveTradingNotEnabled, make_broker
from futbot.contract import get_spec, liquidation_price
from futbot.data import Bar, resample
from futbot.paper import FuturesPaperBot
from futbot.risk import EntryPlan, RiskConfig, RiskManager
from futbot.strategy import Params, Strategy

SPEC = get_spec("coinbase_us_bip")
DAY = 86400


@pytest.mark.parametrize("side", [1, -1])
def test_liquidation_price_is_where_equity_hits_maintenance(side):
    entry, qty, margin, mmr = 100_000.0, 0.05, 1_000.0, 0.05
    liq = liquidation_price(side, entry, qty, margin, mmr)
    equity = margin + side * qty * (liq - entry)
    assert equity == pytest.approx(mmr * qty * liq, rel=1e-9)
    assert (liq < entry) if side > 0 else (liq > entry)


def test_size_risks_one_percent_and_respects_caps():
    rm = RiskManager(RiskConfig(), SPEC)
    plan = rm.plan_entry(0, 10_000, 1, 100_000, 99_000)   # 1% stop
    assert isinstance(plan, EntryPlan)
    assert plan.risk_usd <= 100.0 + 1e-6
    assert plan.risk_usd > 90.0
    assert plan.leverage <= 3.0
    # liquidation well beyond the stop
    assert (plan.entry - plan.liq_price) >= 3 * (plan.entry - plan.stop) * 0.999
    assert (plan.entry - plan.liq_price) / plan.entry >= 0.0999
    # whole contracts only
    assert math.isclose(plan.qty / SPEC.contract_size, round(plan.qty / SPEC.contract_size))


def test_tight_stop_is_capped_by_max_leverage():
    rm = RiskManager(RiskConfig(max_leverage=2.0), SPEC)
    plan = rm.plan_entry(0, 10_000, -1, 100_000, 100_250)   # 0.25% stop would want 4x
    assert isinstance(plan, EntryPlan)
    assert plan.leverage <= 2.0 + 1e-9
    assert plan.liq_price > plan.stop


def test_refusals():
    rm = RiskManager(RiskConfig(), SPEC)
    assert rm.plan_entry(0, 10_000, 1, 100_000, 101_000) == "stop is on the wrong side of the entry"
    assert rm.plan_entry(0, 10_000, 1, 100_000, None) == "no stop-loss"
    assert "too tight" in rm.plan_entry(0, 10_000, 1, 100_000, 99_990)
    assert "too wide" in rm.plan_entry(0, 10_000, 1, 100_000, 80_000)
    assert "too small" in rm.plan_entry(0, 50, 1, 100_000, 99_000)


def test_bot_leverage_cannot_exceed_exchange():
    with pytest.raises(ValueError):
        RiskManager(RiskConfig(max_leverage=20), SPEC)


def test_daily_loss_limit_and_kill_switch():
    rm = RiskManager(RiskConfig(daily_loss_limit=0.03, max_drawdown=0.15), SPEC)
    assert rm.must_flatten(10, 10_000) is None
    assert "daily loss" in rm.must_flatten(20, 9_690)
    assert rm.can_enter(30) == "daily loss limit hit today"
    assert rm.can_enter(DAY + 10) is None            # next UTC day is fine
    rm.must_flatten(DAY + 10, 9_690)
    assert "kill switch" in rm.must_flatten(DAY + 20, 8_400)
    assert "kill switch" in rm.can_enter(5 * DAY)    # stays on until reset
    rm.reset_kill_switch()
    assert rm.can_enter(5 * DAY) is None


def test_losing_streak_cooldown():
    rm = RiskManager(RiskConfig(max_consecutive_losses=2, cooldown_hours=1), SPEC)
    rm.on_trade_closed(100, -10)
    assert rm.can_enter(101) is None
    rm.on_trade_closed(200, -10)
    assert "cooling" in rm.can_enter(201)
    assert rm.can_enter(200 + 3601) is None


def test_live_mode_is_refused():
    assert make_broker("paper", SPEC, 0.0).mode == "paper"
    with pytest.raises(LiveTradingNotEnabled):
        make_broker("live", SPEC, 0.0)


def test_liquidation_loses_margin_only():
    acct = PaperAccount(SPEC, 10_000)
    plan = EntryPlan(1, 0.1, 100_000, 99_000, 2_000, 1.0, 81_000, 100)
    acct.open(plan, 100_000, 0)
    tr = acct.close(80_000, 1, "LIQUIDATED", liquidated=True)
    assert tr.gross == -2_000
    assert acct.cash == pytest.approx(10_000 - 2_000 - SPEC.taker_fee * 0.1 * 100_000)


def _bars(prices, step=3600, wick=0.002):
    out = []
    for i, p in enumerate(prices):
        o = prices[i - 1] if i else p
        out.append(Bar(i * step, o, max(o, p) * (1 + wick), min(o, p) * (1 - wick), p))
    return out


def test_backtest_trend_makes_money_on_a_clean_trend_and_never_liquidates():
    prices = [100_000] * 80 + [100_000 * (1.004 ** i) for i in range(1, 200)]
    r = run_backtest(_bars(prices), Params(kind="trend", fast=5, slow=20), SPEC, RiskConfig(), 10_000)
    assert r.trades
    assert r.end_equity > 10_000
    assert r.liquidations == 0


def test_stop_beats_target_when_both_touched_in_one_bar():
    # mean reversion long with a target, then one huge bar through both levels
    p = Params(kind="meanrev", bb_n=20, bb_k=2.0, rsi_low=40, stop_atr=1.0)
    prices = [100_000 + (50 if i % 2 else -50) for i in range(60)] + [98_500, 98_400]
    bars = _bars(prices, wick=0.0)
    bars.append(Bar(len(bars) * 3600, 98_400, 101_000, 95_000, 99_000))
    bars.append(Bar(len(bars) * 3600, 99_000, 99_100, 98_900, 99_000))
    r = run_backtest(bars, p, SPEC, RiskConfig(), 10_000)
    assert r.trades and r.trades[0].exit_reason.startswith("stop")


def test_resample():
    bars = _bars([1, 2, 3, 4, 5, 6], step=1800)
    big = resample(bars, 3600)
    assert len(big) == 3 and big[0].c == 2 and big[1].o == bars[2].o


def test_paper_bot_opens_and_stops_out(tmp_path):
    cfg = {"futures": {"timeframe_seconds": 60, "start_equity": 10_000,
                       "strategy": {"kind": "trend", "fast": 3, "slow": 8},
                       "risk": {"min_stop_frac": 0.0005}}}
    bot = FuturesPaperBot(cfg, tmp_path)
    t = 1_000_000 * 60.0
    px = 100_000.0
    # flat, then a climb: fast EMA crosses above slow -> long
    for k in range(40):
        if k >= 30:
            px *= 1.002
        for s in (1, 30, 59):
            bot.on_bbo("coinbase", t + k * 60 + s, px - 1, px + 1, "index")
    assert bot.acct.pos is not None and bot.acct.pos.side == 1
    stop = bot.acct.pos.stop
    bot.on_bbo("coinbase", t + 41 * 60, stop - 50, stop - 40, "index")
    assert bot.acct.pos is None
    assert bot.acct.trades[-1].exit_reason == "stop"
    assert (tmp_path / "paper_trades.jsonl").read_text().strip()
    # state survives a restart
    bot2 = FuturesPaperBot(cfg, tmp_path)
    assert bot2.acct.cash == pytest.approx(bot.acct.cash)


def test_kill_file_blocks_entries_and_flattens(tmp_path):
    cfg = {"futures": {"timeframe_seconds": 60, "strategy": {"kind": "trend", "fast": 3, "slow": 8},
                       "risk": {"min_stop_frac": 0.0005}}}
    bot = FuturesPaperBot(cfg, tmp_path)
    (tmp_path / "KILL").write_text("stop")
    t, px = 1_000_000 * 60.0, 100_000.0
    for k in range(40):
        if k >= 30:
            px *= 1.002
        bot.on_bbo("coinbase", t + k * 60 + 1, px - 1, px + 1, "index")
    assert bot.acct.pos is None
