"""Where orders would go. Only the paper broker exists.

Real order placement is deliberately NOT implemented. Asking for any mode
other than "paper" stops the program. Adding a live broker needs:
  1. Jarrod's explicit go-ahead, in writing, for a specific exchange;
  2. weeks of paper results that hold up against the backtest;
  3. a test on the exchange's sandbox (if any) with the smallest size;
  4. exchange-side stop orders, so a crashed bot can't leave a position
     unprotected.
"""
from __future__ import annotations

from .contract import ContractSpec
from .risk import EntryPlan


class PaperBroker:
    mode = "paper"

    def __init__(self, spec: ContractSpec, slippage: float):
        self.spec = spec
        self.slippage = slippage

    def entry_fill(self, side: int, price: float) -> float:
        return price * (1 + side * self.slippage)

    def exit_fill(self, side: int, price: float) -> float:
        return price * (1 - side * self.slippage)

    def place_entry(self, plan: EntryPlan) -> None:
        """Paper: nothing to send."""


class LiveTradingNotEnabled(RuntimeError):
    pass


def make_broker(mode: str, spec: ContractSpec, slippage: float) -> PaperBroker:
    if mode != "paper":
        raise LiveTradingNotEnabled(
            f"futures mode '{mode}' is not available: this bot only paper-trades. "
            "Live trading needs an explicit go-ahead and a reviewed live broker.")
    return PaperBroker(spec, slippage)
