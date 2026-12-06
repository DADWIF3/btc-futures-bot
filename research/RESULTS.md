## First backtest (6 Dec 2026)

> **These numbers are out of date.** They were run before a bug fix: the trend
> strategy never took the reverse trade after an opposite-crossover exit, so it
> sat out every trend that followed one it had traded. Re-run the backtests
> (including `--rolling`) before relying on any figure below.

Data: Hyperliquid BTC perp candles: 4-hour from Aug 2024 (5,000 candles), 1-hour from May 2026,
plus Hyperliquid hourly funding for the 1-hour test. $10,000 start, 0.05% taker fee, 0.02% slippage
per fill, default risk rules. Over Aug 2024 to Dec 2026 BTC fell 28% (and 32% since March 2026).

| Test | Trades | Return | Max drawdown | Liquidations |
|---|---|---|---|---|
| 4h trend, default settings | 72 | +11.4% | 11.0% | 0 |
| 4h breakout, default settings | 89 | +5.9% (positive in all 3 periods) | 9.0% | 0 |
| 4h mean reversion | 36 | -0.8% | 7.1% | 0 |
| **4h walk-forward**: best of 68 settings on Aug 2024 - Mar 2026, then run on Mar - Dec 2026 unseen | 20 | **+9.9%** | 7.6% | 0 |
| 1h trend / breakout / meanrev, default settings | 82 / 93 / 37 | -6.1% / +3.8% / -9.4% | 10-14% | 0 |
| **1h walk-forward** (unseen Sep - Dec 2026) | 26 | **-6.6%** | 11.1% | 0 |

What this says, honestly:

* The 1-hour versions don't work: the best settings on the first two-thirds lost money on the last third.
  This matches the Kalshi research: short timeframes are crowded and efficient.
* The 4-hour trend follower held up on data it hadn't seen (+9.9% while BTC fell 32%), and breakout
  was positive in all three periods. That's encouraging but thin: 20 unseen trades, and most of the
  gain came from riding one long downtrend. A choppy sideways market is where trend followers bleed.
* Taking more risk didn't help: at 2% risk per trade the 15% drawdown kill switch tripped and the bot
  stopped itself, ending at +11% instead of +27%.
* Fees matter less here than on Kalshi (0.02% vs 0.05% taker changed results by 1-2 points).
* The 4h "+27% whole period" figure for the chosen settings is partly in-sample; only the last third counts.

Next: run the paper trader on the VPS for several weeks (4h candles give only ~1 trade every few days)
and compare with this backtest before even discussing real money.

## Strategy comparison on unseen data (6 Dec 2026, after the fixes)

`python -m futbot.backtest --bars data/hl_4h.csv --compare`, run on the VPS.
Hyperliquid 4h candles, 25 Aug 2024 - 6 Dec 2026 (5,000 candles). Rolling
walk-forward: settings re-picked every 300 candles (50 days) on the 1,500
before them, so all 12 test windows (about the last 20 months) are unseen.
Risk 1.5% per trade, 10x cap, 0.05% taker, 0.02% slippage.

| Variant | Windows up | Trades | Return | Win rate | Profit factor | Avg R | Liquidations |
|---|---|---|---|---|---|---|---|
| breakout + chop filter | 7 / 12 | 58 | +10.69% | 29% | 1.27 | 0.15 | 0 |
| trend | 7 / 12 | 67 | +8.64% | 33% | 1.20 | 0.11 | 0 |
| trend + chop filter | 2 / 12 | 13 | +8.12% | 31% | 1.72 | 0.48 | 0 |
| combo + chop filter | 6 / 12 | 46 | +8.07% | 33% | 1.28 | 0.15 | 0 |
| combo (breakout + trend) | 5 / 12 | 61 | +4.35% | 33% | 1.13 | 0.07 | 0 |
| trend + 200-candle EMA | 4 / 12 | 37 | -1.92% | 32% | 0.95 | -0.03 | 0 |
| meanrev | 4 / 12 | 46 | -2.28% | 37% | 0.96 | -0.03 | 0 |
| breakout | 6 / 12 | 76 | -9.55% | 28% | 0.87 | -0.07 | 0 |

What this says:

* The chop filter is the one clear improvement: breakout went from -9.6% to
  +10.7%, combo from +4.4% to +8.1%.
* The best versions make roughly 5-6% a year with profit factors of 1.2-1.3,
  and only about half the 50-day windows were positive. A small edge at best.
* Trend + chop filter barely trades (13 trades): its +8.1% is not reliable.
* No liquidations anywhere.

Next: paper trade trend (`config.toml`) and breakout + chop filter
(`config.breakout.toml`) side by side for several weeks.
