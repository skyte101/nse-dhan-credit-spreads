from typing import Dict, List, Optional, Tuple
from config import (
    FIXED_LOTS,
    MAX_RISK_PER_LOT_INR,
    MAX_PORTFOLIO_SLOTS,
    MAX_PER_SECTOR,
    MIN_CREDIT_YIELD_PCT,
    MAX_BID_ASK_SPREAD_PCT,
    MIN_OPTION_OI,
)
from core.models import OptionLegQuote, TradePlan


def build_idempotency_key(
    trade_date: str,
    symbol: str,
    strategy: str,
    short_strike: float,
    hedge_strike: float,
) -> str:
    """Deterministic unique key preventing duplicate orders on retries."""
    return f"{trade_date.strip()}|{symbol.strip().upper()}|{strategy.strip().upper()}|{short_strike:.2f}|{hedge_strike:.2f}"


def check_portfolio_eligibility(
    symbol: str,
    sector: str,
    open_symbols: List[str],
    sector_counts: Dict[str, int],
) -> Tuple[bool, str]:
    """Enforces max 5 concurrent spreads, 1 spread per symbol, and max 2 per sector."""
    sym = symbol.strip().upper()
    sec = sector.strip().upper() or "UNCLASSIFIED"

    if len(open_symbols) >= MAX_PORTFOLIO_SLOTS:
        return False, f"{sym}: Max {MAX_PORTFOLIO_SLOTS} portfolio slots already full."
    if sym in {s.upper() for s in open_symbols}:
        return False, f"{sym}: Already has an active open spread."
    if sector_counts.get(sec, 0) >= MAX_PER_SECTOR:
        return False, f"{sym}: Sector cap ({MAX_PER_SECTOR} in {sec}) already reached."
    return True, "OK"


def validate_and_size_spread(
    trade_date: str,
    symbol: str,
    sector: str,
    strategy: str,
    tier: str,
    expiry: str,
    dte: int,
    lot_size: int,
    target_short_strike: float,
    target_hedge_strike: float,
    chain_quotes: List[OptionLegQuote],
    conviction: str = "",
) -> Tuple[Optional[TradePlan], str]:
    """
    Pure Stage 2 live option-chain validator and 1-lot risk sizer.
    Snaps target strikes to listed strikes, checks OI/Bid-Ask/Yield, and enforces <= ₹55,000 risk.
    """
    sym = symbol.strip().upper()
    sec = sector.strip().upper() or "UNCLASSIFIED"
    strat = strategy.strip().upper()
    is_call = strat == "BEAR_CALL_SPREAD"

    if lot_size <= 0 or not chain_quotes:
        return None, f"{sym}: Missing lot size or option chain quotes."

    by_strike = {round(q.strike, 4): q for q in chain_quotes}
    listed_strikes = sorted(by_strike.keys())

    if is_call:
        shorts = [k for k in listed_strikes if k >= target_short_strike]
        if not shorts:
            return None, f"{sym}: No listed call strike >= {target_short_strike}."
        short_k = shorts[0]
        hedges = [k for k in listed_strikes if k >= target_hedge_strike and k > short_k]
        if not hedges:
            return None, f"{sym}: No listed call hedge strike >= {target_hedge_strike}."
        hedge_k = hedges[0]
    else:
        shorts = [k for k in listed_strikes if k <= target_short_strike]
        if not shorts:
            return None, f"{sym}: No listed put strike <= {target_short_strike}."
        short_k = shorts[-1]
        hedges = [k for k in listed_strikes if k <= target_hedge_strike and k < short_k]
        if not hedges:
            return None, f"{sym}: No listed put hedge strike <= {target_hedge_strike}."
        hedge_k = hedges[-1]

    s_leg = by_strike[short_k]
    h_leg = by_strike[hedge_k]

    # Live two-way quote & liquidity gates
    if s_leg.bid <= 0 or s_leg.ask <= 0 or h_leg.bid <= 0 or h_leg.ask <= 0:
        return None, f"{sym}: Missing two-way bid/ask quotes on {short_k}/{hedge_k}."
    if s_leg.oi < MIN_OPTION_OI or h_leg.oi < MIN_OPTION_OI:
        return None, f"{sym}: Low OI (Short={s_leg.oi}, Hedge={h_leg.oi} < {MIN_OPTION_OI})."
    if s_leg.bid_ask_spread_pct > MAX_BID_ASK_SPREAD_PCT or h_leg.bid_ask_spread_pct > MAX_BID_ASK_SPREAD_PCT:
        return None, f"{sym}: Wide bid-ask spread (> {MAX_BID_ASK_SPREAD_PCT}%)."

    spread_width = round(abs(hedge_k - short_k), 4)
    net_credit = round(s_leg.mid_price - h_leg.mid_price, 2)
    if spread_width <= 0 or net_credit <= 0:
        return None, f"{sym}: Non-positive net credit ({net_credit}) on {short_k}/{hedge_k}."

    yield_pct = round((net_credit / spread_width) * 100.0, 2)
    if yield_pct < MIN_CREDIT_YIELD_PCT:
        return None, f"{sym}: Live credit yield {yield_pct}% < {MIN_CREDIT_YIELD_PCT}% gate."

    max_risk_per_lot = round((spread_width - net_credit) * lot_size, 2)
    if max_risk_per_lot > MAX_RISK_PER_LOT_INR:
        return None, f"{sym}: 1-lot risk ₹{max_risk_per_lot:,.0f} exceeds ₹{MAX_RISK_PER_LOT_INR:,.0f} starter cap."

    total_risk_inr = round(max_risk_per_lot * FIXED_LOTS, 2)
    idem_key = build_idempotency_key(trade_date, sym, strat, short_k, hedge_k)

    return TradePlan(
        idempotency_key=idem_key,
        symbol=sym,
        sector=sec,
        strategy=strat,
        tier=tier,
        expiry=expiry,
        dte=dte,
        lot_size=lot_size,
        lots=FIXED_LOTS,
        qty=FIXED_LOTS * lot_size,
        short_strike=short_k,
        short_sec_id=s_leg.security_id,
        short_limit_px=s_leg.mid_price,
        hedge_strike=hedge_k,
        hedge_sec_id=h_leg.security_id,
        hedge_limit_px=h_leg.mid_price,
        expected_credit=net_credit,
        expected_yield_pct=yield_pct,
        max_risk_inr=total_risk_inr,
        conviction=conviction,
    ), "OK"
