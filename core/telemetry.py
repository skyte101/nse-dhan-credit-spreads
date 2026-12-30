from dataclasses import dataclass
from typing import Optional
import numpy as np
import pandas as pd
from config import (
    MIN_AVG_DAILY_TURNOVER_INR,
    MIN_CREDIT_YIELD_PCT,
    MIN_SPOT_PRICE_INR,
    MIN_VIX_FOR_BULL_PUT,
)
from core.models import CandidateSetup
from core.strategy_scanner import bs_option_price, evaluate_daily_dataframe

REJECTION_LIQUIDITY = "DROP_LIQUIDITY"
REJECTION_EMA_TREND = "DROP_EMA_TREND"
REJECTION_SWING_PIVOT = "DROP_SWING_PIVOT"
REJECTION_BREACH_FILTER = "DROP_BREACH_FILTER"
REJECTION_EARNINGS_10D = "DROP_EARNINGS_10D"
REJECTION_YIELD_GATE = "DROP_YIELD_GATE"


@dataclass
class TelemetryRunRecord:
    run_date_ist: str
    workflow_name: str
    trigger_delay_sec: int = 0
    runtime_sec: float = 0.0
    universe_total: int = 0
    universe_fetched_pct: float = 0.0
    drop_ema_trend: int = 0
    drop_swing_pivot: int = 0
    drop_breach_filter: int = 0
    drop_earnings_10d: int = 0
    drop_sector_cap: int = 0
    candidates_output: int = 0
    morning_approved_count: int = 0
    drop_oi_lt_500: int = 0
    drop_spread_gt_12pct: int = 0
    drop_risk_gt_55k: int = 0
    orders_executed: int = 0


def diagnose_daily_dataframe(
    symbol: str,
    sector: str,
    df: pd.DataFrame,
    india_vix: float,
    has_upcoming_earnings: bool = False,
) -> tuple[Optional[CandidateSetup], Optional[str]]:
    """
    Pure diagnostic wrapper around evaluate_daily_dataframe.
    Preserves exact CandidateSetup output while classifying the first failing gate
    into canonical funnel telemetry buckets.
    """
    setup = evaluate_daily_dataframe(
        symbol=symbol,
        sector=sector,
        df=df,
        india_vix=india_vix,
        has_upcoming_earnings=has_upcoming_earnings,
    )
    if setup is not None:
        return setup, None

    if df is None or len(df) < 80 or "Volume" not in df.columns:
        return None, REJECTION_LIQUIDITY

    data = df.copy().reset_index(drop=True)
    spot = float(data["Close"].iloc[-1])
    if spot < MIN_SPOT_PRICE_INR:
        return None, REJECTION_LIQUIDITY

    recent_20 = data.tail(20)
    avg_turnover_inr = float((recent_20["Close"] * recent_20["Volume"]).mean())
    if np.isnan(avg_turnover_inr) or avg_turnover_inr < MIN_AVG_DAILY_TURNOVER_INR:
        return None, REJECTION_LIQUIDITY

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

    data["Bull_Cross"] = (data["EMA25"] > data["EMA45"]) & (data["EMA25"].shift(1) <= data["EMA45"].shift(1))
    data["Bear_Cross"] = (data["EMA25"] < data["EMA45"]) & (data["EMA25"].shift(1) >= data["EMA45"].shift(1))

    n = len(data)
    cross_indices = data.index[
        (data["Bull_Cross"] | data["Bear_Cross"]) & (data.index >= n - 16) & (data.index <= n - 3)
    ].tolist()
    if not cross_indices:
        return None, REJECTION_EMA_TREND

    c_idx = cross_indices[-1]
    is_bearish_rev = bool(data.loc[c_idx, "Bear_Cross"])
    if not is_bearish_rev and india_vix < MIN_VIX_FOR_BULL_PUT:
        return None, REJECTION_EMA_TREND

    prev_crosses = data.index[(data["Bull_Cross"] | data["Bear_Cross"]) & (data.index < c_idx)].tolist()
    if not prev_crosses:
        return None, REJECTION_EMA_TREND

    p_idx = prev_crosses[-1]
    prior_seg = data.iloc[p_idx : c_idx + 1]
    if len(prior_seg) < 10:
        return None, REJECTION_EMA_TREND

    peak_spread_atr = ((prior_seg["EMA25"] - prior_seg["EMA45"]).abs() / prior_seg["ATR14"]).max()
    if pd.isna(peak_spread_atr) or peak_spread_atr < 1.5:
        return None, REJECTION_EMA_TREND

    if is_bearish_rev:
        pullbacks = int((prior_seg["Low"] <= prior_seg["EMA25"]).sum())
        if pullbacks < 2 or data.loc[c_idx, "EMA45"] <= data.loc[p_idx, "EMA45"]:
            return None, REJECTION_SWING_PIVOT
        macro_swing = float(prior_seg["High"].max())
    else:
        pullbacks = int((prior_seg["High"] >= prior_seg["EMA25"]).sum())
        if pullbacks < 2 or data.loc[c_idx, "EMA45"] >= data.loc[p_idx, "EMA45"]:
            return None, REJECTION_SWING_PIVOT
        macro_swing = float(prior_seg["Low"].min())

    post_seg = data.iloc[c_idx:]
    curr = data.iloc[-1]
    prev = data.iloc[-2]
    ema25 = float(curr["EMA25"])
    rng = float(curr["High"] - curr["Low"])
    if rng <= 0:
        return None, REJECTION_SWING_PIVOT

    if is_bearish_rev:
        if not (post_seg["Close"] < post_seg["EMA45"]).any():
            return None, REJECTION_SWING_PIVOT
        if float(post_seg["High"].max()) >= macro_swing:
            return None, REJECTION_BREACH_FILTER
        touched_ema25 = curr["High"] >= ema25 * 0.997
        upper_wick = curr["High"] - max(curr["Open"], curr["Close"])
        wick_rej = (upper_wick / rng) >= 0.50 and curr["Close"] < ema25
        engulf = curr["Close"] < curr["Open"] and curr["Close"] < prev["Low"] and curr["Close"] < ema25
        inside = curr["High"] <= prev["High"] and curr["Low"] >= prev["Low"] and curr["Close"] < ema25
        if not (touched_ema25 and (wick_rej or engulf or inside)):
            return None, REJECTION_SWING_PIVOT
        post_pivot = float(post_seg["High"].max())
    else:
        if not (post_seg["Close"] > post_seg["EMA45"]).any():
            return None, REJECTION_SWING_PIVOT
        if float(post_seg["Low"].min()) <= macro_swing:
            return None, REJECTION_BREACH_FILTER
        touched_ema25 = curr["Low"] <= ema25 * 1.003
        lower_wick = min(curr["Open"], curr["Close"]) - curr["Low"]
        wick_rej = (lower_wick / rng) >= 0.50 and curr["Close"] > ema25
        engulf = curr["Close"] > curr["Open"] and curr["Close"] > prev["High"] and curr["Close"] > ema25
        inside = curr["High"] <= prev["High"] and curr["Low"] >= prev["Low"] and curr["Close"] > ema25
        if not (touched_ema25 and (wick_rej or engulf or inside)):
            return None, REJECTION_SWING_PIVOT
        post_pivot = float(post_seg["Low"].min())

    if has_upcoming_earnings:
        return None, REJECTION_EARNINGS_10D

    hv = float(curr["HV20"]) if not pd.isna(curr["HV20"]) and curr["HV20"] > 0 else 0.25
    T = 45.0 / 365.0
    r = 0.065

    def _has_min_yield(anchor: float, is_call: bool) -> bool:
        short_k = round(anchor * (1.005 if is_call else 0.995), 2)
        hedge_k = round(short_k * (1.05 if is_call else 0.95), 2)
        width = abs(hedge_k - short_k)
        if width <= 0:
            return False
        gross_cr = bs_option_price(spot, short_k, T, r, hv, is_call) - bs_option_price(spot, hedge_k, T, r, hv, is_call)
        net_cr = gross_cr * 0.85
        return ((net_cr / width) * 100.0) >= MIN_CREDIT_YIELD_PCT

    if not (_has_min_yield(macro_swing, is_bearish_rev) or _has_min_yield(post_pivot, is_bearish_rev)):
        return None, REJECTION_YIELD_GATE

    return None, REJECTION_YIELD_GATE