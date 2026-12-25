import numpy as np
import pandas as pd
from scipy.stats import norm
from typing import Optional
from config import (
    MIN_AVG_DAILY_TURNOVER_INR,
    MIN_SPOT_PRICE_INR,
    MIN_CREDIT_YIELD_PCT,
    MIN_VIX_FOR_BULL_PUT,
)
from core.models import CandidateSetup


def bs_option_price(S: float, K: float, T: float, r: float, sigma: float, is_call: bool = True) -> float:
    """European Black-Scholes option pricing helper for EOD theoretical yield screening."""
    if T <= 0 or sigma <= 0:
        return max(0.0, S - K) if is_call else max(0.0, K - S)
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    d2 = d1 - sigma * np.sqrt(T)
    if is_call:
        return float(S * norm.cdf(d1) - K * np.exp(-r * T) * norm.cdf(d2))
    return float(K * np.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1))


def evaluate_daily_dataframe(
    symbol: str,
    sector: str,
    df: pd.DataFrame,
    india_vix: float,
    has_upcoming_earnings: bool = False,
) -> Optional[CandidateSetup]:
    """
    Pure domain evaluator for settled Daily OHLCV candles.
    Expects columns: ['DateStr', 'Open', 'High', 'Low', 'Close', 'Volume'].
    Returns CandidateSetup if all liquidity and 5 technical/pricing gates pass; else None.
    """
    if df is None or len(df) < 80:
        return None

    data = df.copy().reset_index(drop=True)

    # --- STAGE 1 LIQUIDITY PROXY GATE (20D Avg Cash Turnover >= ₹50 Cr & Spot >= ₹100) ---
    spot = float(data["Close"].iloc[-1])
    if spot < MIN_SPOT_PRICE_INR:
        return None

    if "Volume" not in data.columns:
        return None
    recent_20 = data.tail(20)
    avg_turnover_inr = float((recent_20["Close"] * recent_20["Volume"]).mean())
    if np.isnan(avg_turnover_inr) or avg_turnover_inr < MIN_AVG_DAILY_TURNOVER_INR:
        return None
    avg_turnover_cr = round(avg_turnover_inr / 1_00_00_000.0, 2)

    # --- INDICATORS: 25 EMA, 45 EMA, ATR(14), HV20 ---
    data["EMA25"] = data["Close"].ewm(span=25, adjust=False).mean()
    data["EMA45"] = data["Close"].ewm(span=45, adjust=False).mean()
    tr = np.maximum(
        data["High"] - data["Low"],
        np.maximum(
            (data["High"] - data["Close"].shift(1)).abs(),
            (data["Low"] - data["Close"].shift(1)).abs(),
        ),
    )
    data["ATR14"] = tr.rolling(14).mean()
    log_ret = np.log(data["Close"] / data["Close"].shift(1))
    data["HV20"] = log_ret.rolling(20).std() * np.sqrt(252)

    # Identify most recent 25/45 EMA crossover (3 to 16 settled bars ago)
    data["Bull_Cross"] = (data["EMA25"] > data["EMA45"]) & (data["EMA25"].shift(1) <= data["EMA45"].shift(1))
    data["Bear_Cross"] = (data["EMA25"] < data["EMA45"]) & (data["EMA25"].shift(1) >= data["EMA45"].shift(1))

    n = len(data)
    cross_indices = data.index[
        (data["Bull_Cross"] | data["Bear_Cross"]) & (data.index >= n - 16) & (data.index <= n - 3)
    ].tolist()
    if not cross_indices:
        return None

    c_idx = cross_indices[-1]
    is_bearish_rev = bool(data.loc[c_idx, "Bear_Cross"])

    # Gate 3: India VIX floor for Bull Put Spreads
    if not is_bearish_rev and india_vix < MIN_VIX_FOR_BULL_PUT:
        return None

    # Locate prior opposite crossover to measure prior multi-leg trend
    prev_crosses = data.index[(data["Bull_Cross"] | data["Bear_Cross"]) & (data.index < c_idx)].tolist()
    if not prev_crosses:
        return None
    p_idx = prev_crosses[-1]
    prior_seg = data.iloc[p_idx : c_idx + 1]
    if len(prior_seg) < 10:
        return None

    # Gate 1: Peak ribbon spread >= 1.5 * ATR(14) + multi-leg impulse pullbacks >= 2
    peak_spread_atr = ((prior_seg["EMA25"] - prior_seg["EMA45"]).abs() / prior_seg["ATR14"]).max()
    if pd.isna(peak_spread_atr) or peak_spread_atr < 1.5:
        return None

    if is_bearish_rev:
        pullbacks = int((prior_seg["Low"] <= prior_seg["EMA25"]).sum())
        if pullbacks < 2 or data.loc[c_idx, "EMA45"] <= data.loc[p_idx, "EMA45"]:
            return None
        macro_swing = float(prior_seg["High"].max())
    else:
        pullbacks = int((prior_seg["High"] >= prior_seg["EMA25"]).sum())
        if pullbacks < 2 or data.loc[c_idx, "EMA45"] >= data.loc[p_idx, "EMA45"]:
            return None
        macro_swing = float(prior_seg["Low"].min())

    # Gate 2: Confirmed close past 45 EMA + retest rejection at 25 EMA on latest settled bar
    post_seg = data.iloc[c_idx:]
    curr = data.iloc[-1]
    prev = data.iloc[-2]
    ema25 = float(curr["EMA25"])
    rng = float(curr["High"] - curr["Low"])
    if rng <= 0:
        return None

    if is_bearish_rev:
        if not (post_seg["Close"] < post_seg["EMA45"]).any():
            return None
        if float(post_seg["High"].max()) >= macro_swing:
            return None
        touched_ema25 = curr["High"] >= ema25 * 0.997
        upper_wick = curr["High"] - max(curr["Open"], curr["Close"])
        wick_rej = (upper_wick / rng) >= 0.50 and curr["Close"] < ema25
        engulf = curr["Close"] < curr["Open"] and curr["Close"] < prev["Low"] and curr["Close"] < ema25
        inside = curr["High"] <= prev["High"] and curr["Low"] >= prev["Low"] and curr["Close"] < ema25
        if not (touched_ema25 and (wick_rej or engulf or inside)):
            return None
        post_pivot = float(post_seg["High"].max())
        rej_type = "WICK_REJ" if wick_rej else ("ENGULF_CLOSE" if engulf else "INSIDE_BAR")
    else:
        if not (post_seg["Close"] > post_seg["EMA45"]).any():
            return None
        if float(post_seg["Low"].min()) <= macro_swing:
            return None
        touched_ema25 = curr["Low"] <= ema25 * 1.003
        lower_wick = min(curr["Open"], curr["Close"]) - curr["Low"]
        wick_rej = (lower_wick / rng) >= 0.50 and curr["Close"] > ema25
        engulf = curr["Close"] > curr["Open"] and curr["Close"] > prev["High"] and curr["Close"] > ema25
        inside = curr["High"] <= prev["High"] and curr["Low"] >= prev["Low"] and curr["Close"] > ema25
        if not (touched_ema25 and (wick_rej or engulf or inside)):
            return None
        post_pivot = float(post_seg["Low"].min())
        rej_type = "WICK_REJ" if wick_rej else ("ENGULF_CLOSE" if engulf else "INSIDE_BAR")

    # Gate 5: Earnings proximity filter
    if has_upcoming_earnings:
        return None

    # Gate 4: Tier C (Macro Extreme) vs Tier B (Post-Crossover Pivot) 45-DTE Pricing Screen
    hv = float(curr["HV20"]) if not pd.isna(curr["HV20"]) and curr["HV20"] > 0 else 0.25
    T = 45.0 / 365.0
    r = 0.065

    def price_tier(anchor: float, is_call: bool):
        short_k = round(anchor * (1.005 if is_call else 0.995), 2)
        hedge_k = round(short_k * (1.05 if is_call else 0.95), 2)
        width = abs(hedge_k - short_k)
        if width <= 0:
            return None
        gross_cr = bs_option_price(spot, short_k, T, r, hv, is_call) - bs_option_price(spot, hedge_k, T, r, hv, is_call)
        net_cr = gross_cr * 0.85  # 15% conservative slippage/tax haircut
        yld = (net_cr / width) * 100.0
        return short_k, hedge_k, round(net_cr, 2), round(yld, 2)

    tier_c = price_tier(macro_swing, is_bearish_rev)
    tier_b = price_tier(post_pivot, is_bearish_rev)

    if tier_c and tier_c[3] >= MIN_CREDIT_YIELD_PCT:
        chosen_tier = "TIER_C_MACRO_EXTREME"
        short_k, hedge_k, est_cr, est_yld = tier_c
    elif tier_b and tier_b[3] >= MIN_CREDIT_YIELD_PCT:
        chosen_tier = "TIER_B_POST_PIVOT"
        short_k, hedge_k, est_cr, est_yld = tier_b
    else:
        return None

    return CandidateSetup(
        scan_date=str(curr["DateStr"]),
        symbol=symbol.strip().upper(),
        sector=sector.strip().upper(),
        strategy="BEAR_CALL_SPREAD" if is_bearish_rev else "BULL_PUT_SPREAD",
        setup_tier=chosen_tier,
        rejection=rej_type,
        spot_close=round(spot, 2),
        short_strike=short_k,
        hedge_strike=hedge_k,
        est_net_credit=est_cr,
        est_yield_pct=est_yld,
        avg_daily_turnover_cr=avg_turnover_cr,
    )
