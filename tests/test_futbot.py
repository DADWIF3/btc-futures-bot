import math
import time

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


def _down_up_down(n1=150, n2=250, n3=300, step=14400):
    prices, p = [], 50_000.0
    for i in range(n1 + n2 + n3):
        drift = -0.004 if i < n1 else (0.004 if i < n1 + n2 else -0.004)
        p *= 1 + drift + 0.002 * math.sin(i)
        prices.append(p)
    return _bars(prices, step=step)


def test_trend_takes_the_reverse_trade_after_a_crossover_exit():
    bars = _down_up_down()
    p = Params(kind="trend", fast=30, slow=50, stop_atr=2, trail_atr=50)
    r = run_backtest(bars, p, SPEC, RiskConfig(), 10_000)
    sides = [t.side for t in r.trades]
    assert sides[:2] == [1, -1]
    assert r.trades[0].exit_reason == "opposite crossover"
    # the short opens at the same open the long closes at
    assert r.trades[1].opened_ts == r.trades[0].closed_ts


def test_paper_bot_reverses_on_crossover(tmp_path):
    cfg = {"futures": {"timeframe_seconds": 60, "start_equity": 10_000,
                       "strategy": {"kind": "trend", "fast": 3, "slow": 8, "trail_atr": 50,
                                    "stop_atr": 3},
                       "risk": {"min_stop_frac": 0.0005}}}
    bot = FuturesPaperBot(cfg, tmp_path)
    t, px = 1_000_000 * 60.0, 100_000.0
    for k in range(80):
        if 30 <= k < 45:
            px *= 1.002
        elif k >= 45:
            px *= 0.9985
        for s in (1, 30, 59):
            bot.on_bbo("coinbase", t + k * 60 + s, px - 1, px + 1, "index")
    assert bot.acct.trades and bot.acct.trades[0].side == 1
    assert bot.acct.trades[0].exit_reason == "opposite crossover"
    assert bot.acct.pos is not None and bot.acct.pos.side == -1


def test_warm_up_builds_4h_candles_from_coinbase_1h(tmp_path, monkeypatch):
    import futbot.paper as paper
    now = 1_800_000_000
    hourly = [Bar(now // 3600 * 3600 - k * 3600, 1, 2, 0.5, 1.5) for k in range(400, 0, -1)]
    asked = []
    monkeypatch.setattr(paper, "fetch_coinbase", lambda name, days: asked.append(name) or hourly)
    monkeypatch.setattr(paper, "fetch_hyperliquid", lambda *a: pytest.fail("should not fall back"))
    monkeypatch.setattr(paper.time, "time", lambda: now)
    bot = FuturesPaperBot({"futures": {"timeframe_seconds": 14400}}, tmp_path)
    bot.warm_up()
    assert asked == ["1h"]
    ts = [c.t for c in bot.candles.candles]
    assert ts and all(x % 14400 == 0 for x in ts) and ts[-1] < now // 14400 * 14400


def test_rolling_walk_forward_is_all_out_of_sample():
    from futbot.backtest import rolling_walk_forward
    bars = _down_up_down(300, 300, 300)
    out = rolling_walk_forward(bars, Params(kind="trend"), SPEC, RiskConfig(), 10_000, None,
                               train_bars=400, test_bars=200, min_trades=1)
    tested = [w for w in out["windows"] if "return_pct" in w]
    assert tested and out["combined_out_of_sample"]["windows"] == len(tested)
    assert tested[0]["from"] == time.strftime("%Y-%m-%d", time.gmtime(bars[400].t))


def test_backtest_cli_uses_config(tmp_path, capsys):
    from futbot.backtest import main
    from futbot.data import save_bars
    save_bars(tmp_path / "b.csv", _down_up_down())
    (tmp_path / "c.toml").write_text(
        '[futures]\ncontract = "generic"\n[futures.strategy]\nkind = "breakout"\nchannel = 30\n'
        '[futures.risk]\nrisk_per_trade = 0.005\n')
    main(["--bars", str(tmp_path / "b.csv"), "--config", str(tmp_path / "c.toml"), "--periods", "1"])
    out = capsys.readouterr().out
    assert "== breakout" in out and "'channel': 30" in out
    assert "'risk_per_trade': 0.005" in out and "contract: generic" in out


def test_efficiency_ratio():
    from futbot.strategy import efficiency_ratio
    straight = efficiency_ratio([float(i) for i in range(20)], 10)
    assert straight[9] is None and straight[10] == pytest.approx(1.0) and straight[-1] == pytest.approx(1.0)
    zigzag = efficiency_ratio([100.0 + (1 if i % 2 else 0) for i in range(21)], 10)
    assert zigzag[-1] == pytest.approx(0.0)


def test_chop_filter_blocks_entries_in_a_sideways_market():
    import random
    rnd, prices = random.Random(7), []
    for i in range(400):   # noise around a flat level: no trend to follow
        prices.append(100_000 + rnd.gauss(0, 400))
    bars = _bars(prices)
    plain = run_backtest(bars, Params(kind="trend", fast=5, slow=20), SPEC, RiskConfig(), 10_000)
    filt = run_backtest(bars, Params(kind="trend", fast=5, slow=20, er_n=30, min_er=0.3),
                        SPEC, RiskConfig(), 10_000)
    assert len(plain.trades) > 5 and len(filt.trades) < len(plain.trades) / 2


def test_combo_needs_breakout_and_trend_to_agree():
    bars = _down_up_down()
    r = run_backtest(bars, Params(kind="combo", fast=20, slow=50, channel=24, exit_channel=12),
                     SPEC, RiskConfig(), 10_000)
    assert r.trades
    s = Strategy(Params(kind="combo", fast=20, slow=50, channel=24))
    s.prepare(bars)
    for t in r.trades:
        i = next(k for k, b in enumerate(bars) if b.t == t.opened_ts) - 1   # signal candle
        assert (s.ind["fast"][i] > s.ind["slow"][i]) == (t.side > 0)


def test_rolling_test_windows_open_no_trades_during_warm_up():
    from futbot.backtest import rolling_walk_forward
    bars = _down_up_down(300, 300, 300)
    out = rolling_walk_forward(bars, Params(kind="trend"), SPEC, RiskConfig(), 10_000, None,
                               train_bars=400, test_bars=200, min_trades=1)
    # run_backtest's trade_from is what keeps warm-up candles from trading
    r = run_backtest(bars[150:600], Params(kind="trend", fast=10, slow=50), SPEC, RiskConfig(),
                     10_000, trade_from=bars[400].t)
    assert all(t.opened_ts >= bars[400].t for t in r.trades)
    assert out["windows"]


def test_compare_ranks_every_variant(capsys):
    from futbot.backtest import VARIANTS, compare
    bars = _down_up_down(300, 300, 300)
    rows = compare(bars, Params(), SPEC, RiskConfig(), 10_000, None, train_bars=400, test_bars=200)
    assert {r["variant"] for r in rows} == set(VARIANTS)
    rets = [r["return_pct"] for r in rows]
    assert rets == sorted(rets, reverse=True)


def test_config_extends_a_base_file(tmp_path):
    from futbot.config import load_config
    (tmp_path / "base.toml").write_text('[futures]\nmode = "paper"\ncontract = "generic"\n'
                                        '[futures.strategy]\nkind = "trend"\nfast = 30\n')
    (tmp_path / "b.toml").write_text('extends = "base.toml"\n[futures]\ndata_dir = "data/b"\n'
                                     '[futures.strategy]\nkind = "breakout"\n')
    cfg = load_config(tmp_path / "b.toml")
    fc = cfg["futures"]
    assert fc["mode"] == "paper" and fc["contract"] == "generic" and fc["data_dir"] == "data/b"
    assert fc["strategy"] == {"kind": "breakout", "fast": 30}


def test_best_now_prints_a_strategy_block(tmp_path, capsys):
    from futbot.backtest import main
    from futbot.data import save_bars
    import random
    rnd, p, prices = random.Random(1), 60_000.0, []
    for i in range(1200):   # noisy regimes, so breakouts come and go
        drift = (-0.003, 0.0, 0.003)[(i // 200) % 3]
        p *= 1 + drift + rnd.gauss(0, 0.012)
        prices.append(p)
    save_bars(tmp_path / "b.csv", _bars(prices, step=14400))
    main(["--bars", str(tmp_path / "b.csv"), "--best-now", "breakout", "--train-bars", "900"])
    out = capsys.readouterr().out
    assert '[futures.strategy]\nkind = "breakout"' in out and "channel = " in out


def test_warm_up_builds_30m_candles_from_coinbase_15m(tmp_path, monkeypatch):
    import futbot.paper as paper
    now = 1_800_000_000
    quarter = [Bar(now // 900 * 900 - k * 900, 1, 2, 0.5, 1.5) for k in range(400, 0, -1)]
    asked = []
    monkeypatch.setattr(paper, "fetch_coinbase", lambda name, days: asked.append(name) or quarter)
    monkeypatch.setattr(paper, "fetch_hyperliquid", lambda *a: pytest.fail("should not fall back"))
    monkeypatch.setattr(paper.time, "time", lambda: now)
    bot = FuturesPaperBot({"futures": {"timeframe_seconds": 1800}}, tmp_path)
    bot.warm_up()
    assert asked == ["15m"]
    assert all(c.t % 1800 == 0 for c in bot.candles.candles)
