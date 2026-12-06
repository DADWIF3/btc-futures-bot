"""Paper futures account: cash, one position at a time, fees, funding and
liquidation. Used by both the backtest and the live paper trader, so the
two count money exactly the same way. It never talks to an exchange."""
from __future__ import annotations

from dataclasses import dataclass, asdict, field

from .contract import ContractSpec
from .risk import EntryPlan


@dataclass
class Position:
    side: int
    qty: float
    entry: float
    stop: float
    margin: float
    liq_price: float
    opened_ts: float
    entry_index: int = 0
    target: float | None = None
    best: float = 0.0
    fees: float = 0.0
    funding: float = 0.0
    reason: str = ""
    risk_usd: float = 0.0

    def unrealized(self, mark: float) -> float:
        return self.side * self.qty * (mark - self.entry)


@dataclass
class ClosedTrade:
    side: int
    qty: float
    entry: float
    exit: float
    opened_ts: float
    closed_ts: float
    gross: float
    fees: float
    funding: float
    net: float
    r_multiple: float
    entry_reason: str
    exit_reason: str
    leverage: float

    def as_dict(self) -> dict:
        return asdict(self)


class PaperAccount:
    def __init__(self, spec: ContractSpec, equity: float):
        self.spec = spec
        self.cash = float(equity)
        self.pos: Position | None = None
        self.trades: list[ClosedTrade] = []
        self.liquidations = 0

    def equity(self, mark: float | None = None) -> float:
        if self.pos is None or mark is None:
            return self.cash
        return self.cash + self.pos.unrealized(mark)

    def open(self, plan: EntryPlan, fill: float, ts: float, index: int = 0,
             target: float | None = None, reason: str = "") -> Position:
        if self.pos is not None:
            raise RuntimeError("already in a position")
        fee = self.spec.taker_fee * plan.qty * fill
        self.cash -= fee
        self.pos = Position(side=plan.side, qty=plan.qty, entry=fill, stop=plan.stop,
                            margin=plan.margin, liq_price=plan.liq_price, opened_ts=ts,
                            entry_index=index, target=target, best=fill, fees=fee,
                            reason=reason, risk_usd=plan.risk_usd)
        return self.pos

    def charge_funding(self, rate: float, mark: float) -> float:
        """Positive rate: longs pay shorts. Returns what we paid (negative = received)."""
        if self.pos is None or not rate:
            return 0.0
        pay = self.pos.side * self.pos.qty * mark * rate
        self.cash -= pay
        self.pos.funding += pay
        return pay

    def close(self, fill: float, ts: float, reason: str, maker: bool = False,
              liquidated: bool = False) -> ClosedTrade:
        p = self.pos
        if p is None:
            raise RuntimeError("no position")
        if liquidated:
            # isolated margin: the whole posted margin is gone
            gross = -p.margin
            fee = 0.0
            self.liquidations += 1
        else:
            gross = p.unrealized(fill)
            fee = (self.spec.maker_fee if maker else self.spec.taker_fee) * p.qty * fill
        self.cash += gross - fee
        fees = p.fees + fee
        net = gross - fees - p.funding
        notional_eq = self.cash - net  # equity before this trade
        tr = ClosedTrade(side=p.side, qty=p.qty, entry=p.entry, exit=fill, opened_ts=p.opened_ts,
                         closed_ts=ts, gross=gross, fees=fees, funding=p.funding, net=net,
                         r_multiple=net / p.risk_usd if p.risk_usd else 0.0,
                         entry_reason=p.reason, exit_reason=reason,
                         leverage=p.qty * p.entry / notional_eq if notional_eq > 0 else 0.0)
        self.trades.append(tr)
        self.pos = None
        return tr
