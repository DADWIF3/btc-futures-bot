"""Contract specs and the margin / liquidation math, in one place.

All futures here are "linear": profit in dollars = BTC quantity x price change.

Isolated-margin model (used for every position the bot opens):
    notional        = qty x price
    margin posted   = notional / leverage
    maintenance     = maint_rate x qty x mark
    liquidated when   margin + unrealized P&L  <=  maintenance

    long  liquidation price = (entry - margin/qty) / (1 - maint_rate)
    short liquidation price = (entry + margin/qty) / (1 + maint_rate)

Exchanges compute this slightly differently (Coinbase US uses your whole
futures balance as collateral by default). Treating every trade as if only
its own margin protects it is the conservative choice: the real liquidation
price is never closer than the one we compute, as long as the bot is the
only thing using the account.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict


@dataclass
class ContractSpec:
    name: str
    contract_size: float          # BTC per contract
    exchange_max_leverage: float  # the most the exchange allows
    taker_fee: float              # fraction of notional, e.g. 0.0005 = 0.05%
    maker_fee: float
    maint_rate: float             # maintenance margin as a fraction of notional
    funding_hours: float = 1.0    # how often funding accrues
    notes: str = ""

    def round_qty(self, btc: float) -> float:
        """Round DOWN to whole contracts (never more size than asked)."""
        n = int(btc / self.contract_size + 1e-9)
        return n * self.contract_size

    def as_dict(self) -> dict:
        return asdict(self)


# Values to re-check against the exchange before any live trading.
PRESETS: dict[str, ContractSpec] = {
    # Coinbase Financial Markets "nano Bitcoin perpetual-style futures" (BIP):
    # 0.01 BTC per contract, up to 10x intraday, funding accrues hourly and
    # settles twice a day, 5-year expiry, trades 24/7. Fees: the launch
    # announcement advertised 0.02%; we default to a more cautious 0.05% taker.
    "coinbase_us_bip": ContractSpec(
        name="coinbase_us_bip", contract_size=0.01, exchange_max_leverage=10.0,
        taker_fee=0.0005, maker_fee=0.0002, maint_rate=0.05, funding_hours=1.0,
        notes="CFTC-regulated, US. Verify fees and margin rates in your account before live."),
    # Kraken's CFTC-regulated US perpetuals (listed on Bitnomial). Contract
    # details are not well documented yet; generic values until confirmed.
    "kraken_us_perp": ContractSpec(
        name="kraken_us_perp", contract_size=0.001, exchange_max_leverage=10.0,
        taker_fee=0.0005, maker_fee=0.0002, maint_rate=0.05, funding_hours=8.0,
        notes="Placeholder numbers: confirm before use."),
    # Anything else: small contracts, cautious fees.
    "generic": ContractSpec(
        name="generic", contract_size=0.001, exchange_max_leverage=10.0,
        taker_fee=0.0005, maker_fee=0.0002, maint_rate=0.05, funding_hours=1.0),
}


def get_spec(name: str, overrides: dict | None = None) -> ContractSpec:
    if name not in PRESETS:
        raise ValueError(f"unknown contract '{name}'. Choose from: {', '.join(PRESETS)}")
    d = PRESETS[name].as_dict()
    for k, v in (overrides or {}).items():
        if k in d and v is not None:
            d[k] = v
    return ContractSpec(**d)


def liquidation_price(side: int, entry: float, qty: float, margin: float, maint_rate: float) -> float:
    """side = +1 long, -1 short. Returns the mark price at which the position
    is liquidated under the isolated-margin model above."""
    if qty <= 0:
        raise ValueError("qty must be positive")
    if side > 0:
        return max(0.0, (entry - margin / qty) / (1.0 - maint_rate))
    return (entry + margin / qty) / (1.0 + maint_rate)
