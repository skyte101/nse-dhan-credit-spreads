from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class CandidateSetup:
    """Output of the EOD Daily 25/45 EMA scanner for a single liquid F&O stock."""
    scan_date: str
    symbol: str
    sector: str
    strategy: str                  # "BEAR_CALL_SPREAD" or "BULL_PUT_SPREAD"
    setup_tier: str                # "TIER_C_MACRO_EXTREME" or "TIER_B_POST_PIVOT"
    rejection: str                 # "WICK_REJ", "ENGULF_CLOSE", or "INSIDE_BAR"
    spot_close: float
    short_strike: float
    hedge_strike: float
    est_net_credit: float
    est_yield_pct: float
    avg_daily_turnover_cr: float
    action: str = "PENDING"
    conviction_1_to_5: str = ""
    notes: str = ""


@dataclass(frozen=True)
class OptionLegQuote:
    """Normalized live option quote for a single strike from a broker option chain."""
    strike: float
    security_id: str
    bid: float
    ask: float
    oi: int

    @property
    def mid_price(self) -> float:
        return round(0.5 * (self.bid + self.ask), 2)

    @property
    def bid_ask_spread_pct(self) -> float:
        mid = self.mid_price
        if mid <= 0:
            return 999.0
        return round(((self.ask - self.bid) / mid) * 100.0, 2)


@dataclass(frozen=True)
class TradePlan:
    """Validated, sized execution plan ready for hedge-first limit order placement."""
    idempotency_key: str
    symbol: str
    sector: str
    strategy: str
    tier: str
    expiry: str
    dte: int
    lot_size: int
    lots: int
    qty: int
    short_strike: float
    short_sec_id: str
    short_limit_px: float
    hedge_strike: float
    hedge_sec_id: str
    hedge_limit_px: float
    expected_credit: float
    expected_yield_pct: float
    max_risk_inr: float
    conviction: str = ""


@dataclass(frozen=True)
class FillRecord:
    """Audited post-execution record written to trading_journal_credit_spreads.csv."""
    entry_date: str
    symbol: str
    sector: str
    tier: str
    strategy: str
    expiry: str
    t_minus_4_alert: str
    lots: int
    qty: int
    short_strike: float
    short_sec_id: str
    hedge_strike: float
    hedge_sec_id: str
    actual_short_fill: float
    actual_hedge_fill: float
    actual_net_credit: float
    actual_yield_pct: float
    actual_max_risk_inr: float
    target_75pct_exit_debit: float
    conviction_1_to_5: str = ""
    status: str = "OPEN"
    exit_date: str = ""
    exit_debit: str = ""
    net_pnl_inr: str = ""
    exit_reason: str = ""


@dataclass(frozen=True)
class LifecycleAlert:
    """Intraday position check outcome (75% profit target, T-4 expiry, or auto-closed P&L)."""
    symbol: str
    alert_type: str                # "PROFIT_75_PCT", "EXPIRY_T_MINUS_4", or "AUTO_RECONCILED_CLOSE"
    urgent: bool
    message: str
    details: dict = field(default_factory=dict)
