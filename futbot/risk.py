"""Risk rules for the futures bot. Every entry and every bar goes through here.

The rules, in plain words:
  1. Every trade has a stop-loss. No stop, no trade.
  2. Size comes from the stop: if the stop is hit, we lose about
     `risk_per_trade` of the account (fees and slippage included).
     Leverage is a result of that, and is capped at `max_leverage`
     (default 3x, well under the exchange's 10x).
  3. Liquidation guard: the liquidation price must be at least
     `liq_buffer` times further away than the stop (default 3x), and at
     least `min_liq_distance` away in percent. If the cheapest margin
     doesn't give that, we post more margin; if the account can't, no trade.
  4. Daily loss limit: when the day's loss (realized + open) reaches
     `daily_loss_limit` of the day's starting equity, close everything and
     stop until the next UTC day.
  5. Drawdown kill switch: when equity falls `max_drawdown` below its peak,
     close everything and stop for good until a person resets it.
  6. After `max_consecutive_losses` losing trades in a row, pause for
     `cooldown_hours`.
  7. At most `max_trades_per_day` entries per UTC day.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .contract import ContractSpec, liquidation_price


@dataclass
class RiskConfig:
    max_leverage: float = 3.0
    risk_per_trade: float = 0.01
    min_stop_frac: float = 0.002       # stops tighter than 0.2% are noise
    max_stop_frac: float = 0.06        # stops wider than 6% are not a plan
    liq_buffer: float = 3.0
    min_liq_distance: float = 0.10     # liquidation at least 10% away
    daily_loss_limit: float = 0.03
    max_drawdown: float = 0.15
    max_consecutive_losses: int = 4
    cooldown_hours: float = 12.0
    max_trades_per_day: int = 6
    max_notional_usd: float = 50_000.0
    slippage: float = 0.0002           # assumed per fill, fraction of price

    @classmethod
    def from_dict(cls, d: dict | None) -> "RiskConfig":
        d = d or {}
        return cls(**{k: type(getattr(cls(), k))(v) for k, v in d.items() if hasattr(cls(), k)})


@dataclass
class EntryPlan:
    side: int
    qty: float
    entry: float
    stop: float
    margin: float
    leverage: float
    liq_price: float
    risk_usd: float


@dataclass
class RiskState:
    day: int = -1
    day_start_equity: float = 0.0
    peak_equity: float = 0.0
    trades_today: int = 0
    consecutive_losses: int = 0
    cooldown_until: float = 0.0
    halted_day: int = -1
    killed: bool = False
    kill_reason: str = ""


class RiskManager:
    def __init__(self, cfg: RiskConfig, spec: ContractSpec):
        if cfg.max_leverage > spec.exchange_max_leverage:
            raise ValueError(f"max_leverage {cfg.max_leverage} is above the exchange limit "
                             f"{spec.exchange_max_leverage}")
        if cfg.liq_buffer < 1.5:
            raise ValueError("liq_buffer below 1.5 leaves the stop too close to liquidation")
        self.cfg = cfg
        self.spec = spec
        self.state = RiskState()

    # ------------------------------------------------------------ bookkeeping
    def new_bar(self, ts: float, equity: float) -> None:
        day = int(ts // 86400)
        st = self.state
        if day != st.day:
            st.day, st.day_start_equity, st.trades_today = day, equity, 0
        st.peak_equity = max(st.peak_equity, equity)

    def must_flatten(self, ts: float, equity: float) -> str | None:
        """Call with mark-to-market equity. Returns a reason if every
        position must be closed now."""
        st, c = self.state, self.cfg
        self.new_bar(ts, equity)
        if st.killed:
            return st.kill_reason
        if st.peak_equity > 0 and equity <= st.peak_equity * (1 - c.max_drawdown):
            st.killed = True
            st.kill_reason = (f"drawdown kill switch: equity {equity:.2f} is "
                              f"{c.max_drawdown:.0%} below peak {st.peak_equity:.2f}")
            return st.kill_reason
        if st.day_start_equity > 0 and equity <= st.day_start_equity * (1 - c.daily_loss_limit):
            st.halted_day = st.day
            return f"daily loss limit ({c.daily_loss_limit:.1%}) reached"
        return None

    def on_trade_closed(self, ts: float, pnl: float) -> None:
        st = self.state
        if pnl < 0:
            st.consecutive_losses += 1
            if st.consecutive_losses >= self.cfg.max_consecutive_losses:
                st.cooldown_until = ts + self.cfg.cooldown_hours * 3600
                st.consecutive_losses = 0
        else:
            st.consecutive_losses = 0

    def reset_kill_switch(self) -> None:
        """Only a person should call this (python -m futbot.paper --reset-kill)."""
        self.state.killed = False
        self.state.kill_reason = ""
        self.state.peak_equity = 0.0

    # ------------------------------------------------------------ entries
    def can_enter(self, ts: float) -> str | None:
        st = self.state
        if st.killed:
            return st.kill_reason
        if st.halted_day == int(ts // 86400):
            return "daily loss limit hit today"
        if ts < st.cooldown_until:
            return "cooling down after a losing streak"
        if st.trades_today >= self.cfg.max_trades_per_day:
            return "max trades per day"
        return None

    def plan_entry(self, ts: float, equity: float, side: int, entry: float,
                   stop: float) -> EntryPlan | str:
        """Returns an EntryPlan, or a string saying why the trade is refused."""
        why = self.can_enter(ts)
        if why:
            return why
        c, spec = self.cfg, self.spec
        if side not in (1, -1):
            return "bad side"
        if stop is None or stop <= 0:
            return "no stop-loss"
        if (side > 0 and stop >= entry) or (side < 0 and stop <= entry):
            return "stop is on the wrong side of the entry"
        dist = abs(entry - stop)
        frac = dist / entry
        if frac < c.min_stop_frac:
            return f"stop too tight ({frac:.3%})"
        if frac > c.max_stop_frac:
            return f"stop too wide ({frac:.2%})"
        # loss per BTC if the stop fills: price move + both fees + slippage
        per_btc = dist + spec.taker_fee * (entry + stop) + c.slippage * (entry + stop)
        risk_usd = equity * c.risk_per_trade
        qty = risk_usd / per_btc
        qty = min(qty, equity * c.max_leverage / entry, c.max_notional_usd / entry)
        qty = spec.round_qty(qty)
        if qty <= 0:
            return "account too small for one contract at this stop"
        notional = qty * entry
        # margin: the minimum for max_leverage, raised if needed so that
        # liquidation sits far enough beyond the stop
        need = max(c.liq_buffer * dist, c.min_liq_distance * entry)
        mmr = spec.maint_rate
        if side > 0:
            req = qty * (entry - (entry - need) * (1 - mmr))
        else:
            req = qty * ((entry + need) * (1 + mmr) - entry)
        margin = max(notional / c.max_leverage, req)
        if margin > equity:
            return "not enough equity to keep liquidation safely beyond the stop"
        liq = liquidation_price(side, entry, qty, margin, mmr)
        if abs(entry - liq) < need * 0.999:
            return "liquidation too close"
        self.state.trades_today += 1
        return EntryPlan(side=side, qty=qty, entry=entry, stop=stop, margin=margin,
                         leverage=notional / equity, liq_price=liq,
                         risk_usd=qty * per_btc)
