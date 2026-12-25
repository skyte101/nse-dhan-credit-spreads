import datetime
import numpy as np
import pandas as pd
from core.models import OptionLegQuote
from core.strategy_scanner import evaluate_daily_dataframe
from core.risk_sizer import (
    build_idempotency_key,
    check_portfolio_eligibility,
    validate_and_size_spread,
)
from core.lifecycle_rules import build_fill_record, evaluate_open_spread


def _build_synthetic_bear_reversal_df(avg_volume: float = 1_200_000.0) -> pd.DataFrame:
    """
    Constructs a 120-bar Daily OHLCV series that cleanly satisfies:
    - Stage 1 liquidity (>= ₹50 Cr turnover & Spot >= ₹100)
    - Prior multi-leg uptrend with >= 2 pullbacks to EMA25 and ribbon spread >= 1.5 * ATR14
    - Recent Bearish 25/45 EMA crossover (7 bars ago), close below EMA45, and wick rejection at EMA25 on last bar
    """
    n = 120
    dates = pd.bdate_range(end="2026-12-24", periods=n)
    closes = np.zeros(n)

    # 1. Base consolidation (bars 0..24) around 950
    closes[:25] = np.linspace(940, 960, 25)

    # 2. Multi-leg uptrend (bars 25..104) with 3 sharp pullbacks so EMA25 crosses above EMA45 and widens > 1.5*ATR
    up_legs = np.linspace(965, 1280, 80)
    for i in range(80):
        # Inject periodic pullbacks every 18 bars to touch EMA25
        dip = -38.0 if (i % 18 in (12, 13, 14)) else 0.0
        closes[25 + i] = up_legs[i] + dip

    # 3. Sharp reversal breakdown (bars 105..117) forcing EMA25 < EMA45 and Close < EMA45
    closes[105:118] = np.linspace(1210, 1065, 13)

    # 4. Retest bounce to EMA25 on bar 118, followed by clean wick rejection below EMA25 on bar 119
    closes[118] = 1095.0
    closes[119] = 1102.0

    opens = closes + 4.0
    highs = np.maximum(opens, closes) + 8.0
    lows = np.minimum(opens, closes) - 8.0

    # Craft bar 119 specifically: compute approximate EMA25 (~1125) and spike high into it with upper wick >= 50% range
    ema25_est = pd.Series(closes).ewm(span=25, adjust=False).mean().iloc[-1]
    opens[-1] = round(ema25_est - 18.0, 2)
    closes[-1] = round(ema25_est - 22.0, 2)
    highs[-1] = round(ema25_est + 2.0, 2)   # Touches >= 0.997 * EMA25
    lows[-1] = round(ema25_est - 24.0, 2)   # Range = 26, upper wick = 20 (76.9% >= 50%)

    return pd.DataFrame({
        "DateStr": [d.strftime("%Y-%m-%d") for d in dates],
        "Open": opens,
        "High": highs,
        "Low": lows,
        "Close": closes,
        "Volume": np.full(n, avg_volume),
    })


# --- 1. STRATEGY SCANNER & STAGE 1 LIQUIDITY TESTS ---

def test_scanner_accepts_liquid_bear_call_reversal():
    df = _build_synthetic_bear_reversal_df(avg_volume=1_200_000.0)  # ~₹132 Cr turnover
    res = evaluate_daily_dataframe("RELIANCE", "ENERGY", df, india_vix=13.0, has_upcoming_earnings=False)
    assert res is not None
    assert res.symbol == "RELIANCE"
    assert res.strategy == "BEAR_CALL_SPREAD"
    assert res.setup_tier in ("TIER_C_MACRO_EXTREME", "TIER_B_POST_PIVOT")
    assert res.est_yield_pct >= 8.0
    assert res.avg_daily_turnover_cr >= 50.0


def test_scanner_rejects_illiquid_stock_below_50cr_turnover():
    df = _build_synthetic_bear_reversal_df(avg_volume=100_000.0)  # ~₹11 Cr turnover (< ₹50 Cr gate)
    res = evaluate_daily_dataframe("ILLIQUIDCO", "OTHER", df, india_vix=15.0, has_upcoming_earnings=False)
    assert res is None


def test_scanner_rejects_upcoming_earnings():
    df = _build_synthetic_bear_reversal_df(avg_volume=1_200_000.0)
    res = evaluate_daily_dataframe("INFY", "IT", df, india_vix=15.0, has_upcoming_earnings=True)
    assert res is None


# --- 2. RISK SIZER, PORTFOLIO CAPS & STAGE 2 LIVE CHAIN TESTS ---

def test_portfolio_and_sector_caps():
    ok, _ = check_portfolio_eligibility("TCS", "IT", ["INFY", "WIPRO"], {"IT": 2})
    assert not ok  # Max 2 per sector hit

    ok_dup, _ = check_portfolio_eligibility("INFY", "IT", ["INFY"], {"IT": 1})
    assert not ok_dup  # Duplicate symbol blocked

    ok_full, _ = check_portfolio_eligibility("LT", "INFRA", ["A", "B", "C", "D", "E"], {"OTHER": 1})
    assert not ok_full  # Max 5 portfolio slots hit

    ok_pass, _ = check_portfolio_eligibility("LT", "INFRA", ["INFY", "SBIN"], {"IT": 1, "BANKING": 1})
    assert ok_pass


def test_validate_and_size_spread_1_lot_ok_and_risk_cap():
    chain = [
        OptionLegQuote(strike=1200.0, security_id="1001", bid=19.5, ask=20.5, oi=2500),  # mid = 20.0
        OptionLegQuote(strike=1250.0, security_id="1002", bid=7.8, ask=8.2, oi=1800),    # mid = 8.0 -> cr = 12.0, width = 50 -> 24% yield
    ]
    # Lot size 500 -> 1-lot risk = (50 - 12) * 500 = ₹19,000 (<= ₹55,000)
    plan, reason = validate_and_size_spread(
        trade_date="2026-12-26",
        symbol="SBIN",
        sector="BANKING",
        strategy="BEAR_CALL_SPREAD",
        tier="TIER_B_POST_PIVOT",
        expiry="2027-01-28",
        dte=33,
        lot_size=500,
        target_short_strike=1195.0,
        target_hedge_strike=1245.0,
        chain_quotes=chain,
    )
    assert plan is not None, reason
    assert plan.lots == 1
    assert plan.qty == 500
    assert plan.expected_credit == 12.0
    assert plan.max_risk_inr == 19000.0
    assert plan.idempotency_key == build_idempotency_key("2026-12-26", "SBIN", "BEAR_CALL_SPREAD", 1200.0, 1250.0)

    # Oversized lot (lot_size = 2000 -> risk = ₹76,000 > ₹55,000 ceiling) must be rejected
    big_plan, big_reason = validate_and_size_spread(
        trade_date="2026-12-26",
        symbol="SBIN",
        sector="BANKING",
        strategy="BEAR_CALL_SPREAD",
        tier="TIER_B_POST_PIVOT",
        expiry="2027-01-28",
        dte=33,
        lot_size=2000,
        target_short_strike=1195.0,
        target_hedge_strike=1245.0,
        chain_quotes=chain,
    )
    assert big_plan is None
    assert "exceeds" in big_reason


def test_validate_rejects_low_oi_and_wide_bid_ask():
    illiquid_chain = [
        OptionLegQuote(strike=1200.0, security_id="1001", bid=15.0, ask=25.0, oi=120),  # Wide spread + low OI
        OptionLegQuote(strike=1250.0, security_id="1002", bid=7.8, ask=8.2, oi=1800),
    ]
    plan, _ = validate_and_size_spread(
        trade_date="2026-12-26",
        symbol="SBIN",
        sector="BANKING",
        strategy="BEAR_CALL_SPREAD",
        tier="TIER_B_POST_PIVOT",
        expiry="2027-01-28",
        dte=33,
        lot_size=500,
        target_short_strike=1200.0,
        target_hedge_strike=1250.0,
        chain_quotes=illiquid_chain,
    )
    assert plan is None


# --- 3. LIFECYCLE RULES (75% TARGET, T-4 EXPIRY, AUTO-EXIT RECONCILIATION) ---

def test_lifecycle_75pct_target_and_auto_close_reconciliation():
    rec = build_fill_record(
        entry_date="2026-12-26",
        symbol="SBIN",
        sector="BANKING",
        tier="TIER_B_POST_PIVOT",
        strategy="BEAR_CALL_SPREAD",
        expiry="2027-01-28",
        lots=1,
        qty=500,
        short_strike=1200.0,
        short_sec_id="1001",
        hedge_strike=1250.0,
        hedge_sec_id="1002",
        short_fill_px=20.0,
        hedge_fill_px=8.0,
    )
    assert rec.actual_net_credit == 12.0
    assert rec.target_75pct_exit_debit == 3.0
    assert rec.t_minus_4_alert == "2027-01-24"

    # Case A: Open position with +₹4,800 MTM (buyback debit = 12 - 9.6 = 2.4 <= 3.0 -> 75% target hit!)
    live_pos_target_hit = {
        "1001": {"netQty": -500, "unrealizedProfit": 6000.0},
        "1002": {"netQty": 500, "unrealizedProfit": -1200.0},
    }
    updated_a, alerts_a = evaluate_open_spread(rec, datetime.date(2027, 1, 10), live_pos_target_hit)
    assert updated_a.status == "OPEN"
    assert any(a.alert_type == "PROFIT_75_PCT" for a in alerts_a)

    # Case B: Position closed by user (netQty == 0 on both legs, realized profit = +₹4,750) -> Auto-reconciled CLOSED
    live_pos_closed = {
        "1001": {"netQty": 0, "realizedProfit": 6250.0},
        "1002": {"netQty": 0, "realizedProfit": -1500.0},
    }
    updated_b, alerts_b = evaluate_open_spread(rec, datetime.date(2027, 1, 12), live_pos_closed)
    assert updated_b.status == "CLOSED"
    assert updated_b.exit_date == "2027-01-12"
    assert float(updated_b.net_pnl_inr) == 4750.0
    assert any(a.alert_type == "AUTO_RECONCILED_CLOSE" for a in alerts_b)
