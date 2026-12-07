# BTC futures leverage bot (paper only)

A standalone bot, separate from the Kalshi 15-minute bot (it reuses that bot's exchange feed code). It trades BTC perpetual-style
futures **on paper**: it reads live prices, decides, and records what it
would have done. **It cannot place real orders.** Any `mode` other than
`"paper"` refuses to start, and there is no live broker in the code.

**Read this first:** leverage magnifies losses exactly as much as gains.
No strategy here has a proven edge. The backtest below is a starting point
for paper trading, not a reason to put money in.

## Which exchange

Built exchange-agnostic. Contract presets live in `futbot/contract.py`:

| Preset | What | Notes |
|---|---|---|
| `coinbase_us_bip` (default) | Coinbase Financial Markets nano BTC perpetual-style futures | CFTC-regulated, US. 0.01 BTC per contract, up to 10x intraday, funding accrues hourly and settles twice a day, trades 24/7, 5-year expiry ([Coinbase](https://www.coinbase.com/learn/futures/us-perpetual-style-futures-101)). Fees default to a cautious 0.05% taker / 0.02% maker. |
| `kraken_us_perp` | Kraken's CFTC-regulated US perps, listed on Bitnomial | Contract details are placeholders until confirmed ([Kraken](https://blog.kraken.com/product/kraken-derivatives-us/first-cftc-regulated-perpetual-futures-for-us-traders)). |
| `generic` | anything else | Small contracts, cautious fees. |

Offshore perpetual exchanges (Binance, Bybit, ...) are not offered to US residents.

## Risk rules (all in `config.toml` `[futures.risk]`)

| Rule | Default | What it does |
|---|---|---|
| Stop-loss | always | No stop, no trade. |
| Risk per trade | 1.5% | Size is set so a stop-out (fees and slippage included) loses about 1.5% of the account. |
| Max leverage | 10x | The exchange's maximum; the bot refuses a setting above it. In practice the risk-per-trade sizing sets leverage. |
| Liquidation guard | 3x the stop distance, and at least 10% away | If the minimum margin doesn't give that, the bot posts more margin. If the account can't, no trade. Liquidation is modelled as isolated margin (conservative). |
| Daily loss limit | 3% | Close everything; no new trades until the next UTC day. |
| Drawdown kill switch | 15% below peak | Close everything and stop until a person runs `python -m futbot.paper --reset-kill`. |
| Losing streak | 4 in a row | Pause 12 hours. |
| Trades per day | 6 | |
| Kill file | `data/KILL` | Create it to flatten and stop entries; delete it to resume. |
| Stale prices | 15 s | No entries on a stale feed. |

Leverage is a result of the stop, not a target: with 1% risk and a 3% stop,
the position is about 0.33x the account. In the backtest the bot averaged
**0.3x to 0.4x** and never went above 0.7x. That's what strict risk control
looks like. Raising `risk_per_trade` raises leverage *and* drawdown.

## How it works

* `data.py` downloads candles (Hyperliquid, or Coinbase from the VPS) and funding rates.
* `strategy.py`: four rule sets: `trend` (EMA crossover, ATR stop, trailing stop),
  `breakout` (channel breakout), `combo` (a breakout only when the EMA trend agrees),
  `meanrev` (Bollinger + RSI). Optional filters: `er_n`/`min_er` (chop filter: skip entries
  when price is going sideways) and `regime_ema` (only trade with the long-term trend).
  Decisions at candle close only.
* `risk.py` sizes every trade and enforces the rules above.
* `account.py` is the paper account (fees, funding, liquidation), shared by the backtest and the live paper trader.
* `backtest.py`: fills at the next candle's open plus slippage; stop wins if a candle touches stop and target;
  gaps through the stop fill at the open; gaps through liquidation lose the whole margin.
* `paper.py` is the live paper trader. It uses the same exchange websockets as the recorder
  (median of Coinbase, Kraken, Bitstamp, Gemini, Crypto.com mids) and checks stops on every price update.

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest
```

## Commands

```bash
# history
python -m futbot.data --interval 4h --out data/hl_4h.csv
python -m futbot.data --funding --days 220 --out data/hl_funding.csv
python -m futbot.data --source coinbase --interval 1h --days 365 --out data/cb_1h.csv

# backtest (whole period + 3 sub-periods), and the honest walk-forward tests.
# Strategy, risk and contract settings come from config.toml; flags override them.
python -m futbot.backtest --bars data/hl_4h.csv --kind all
python -m futbot.backtest --bars data/hl_4h.csv --kind all --walk-forward
python -m futbot.backtest --bars data/hl_4h.csv --kind all --rolling   # re-picks settings every 300 candles
python -m futbot.backtest --bars data/hl_4h.csv --compare   # every strategy + filter, ranked on unseen data

# paper trading
python -m futbot.paper
python -m futbot.report
```

On the VPS: `deploy/btc-futures-paper.service` (instructions inside). To run extra paper bots
beside it (breakout + chop, trend + chop, combo + chop), each with its own account: `bash deploy/setup_variants.sh`.
Check them with `python -m futbot.report --dir data/<name>`. Raw backtest output is in `research/`.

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
