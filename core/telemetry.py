import calendar
from dataclasses import dataclass
import datetime
from typing import List, Optional
import numpy as np
import pandas as pd
from config import (
    MIN_AVG_DAILY_TURNOVER_INR,
    MIN_CREDIT_YIELD_PCT,
    MIN_SPOT_PRICE_INR,
    MIN_VIX_FOR_BULL_PUT,
)
from core.models import CandidateSetup, FillRecord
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


@dataclass
class ShadowOutcomeRecord:
    shadow_id: str
    scan_date: str
    symbol: str
    sector: str
    strategy: str
    setup_tier: str
    spot_close: float
    short_strike: float
    hedge_strike: float
    est_net_credit: float
    est_yield_pct: float
    target_expiry: str
    operator_action: str = "PENDING"
    morning_gate_result: str = "PENDING_MORNING"
    status: str = "OPEN"
    evaluated_date: str = ""
    extreme_underlying_px: str = ""
    final_close_px: str = ""
    shadow_outcome: str = "OPEN"


@dataclass
class WeeklyAuditSummary:
    report_date_ist: str
    window_start_ist: str
    weekly_eod_runs: int
    weekly_morning_runs: int
    avg_trigger_delay_sec: float
    max_trigger_delay_sec: int
    avg_universe_health_pct: float
    weekly_candidates_output: int
    weekly_morning_approved: int
    weekly_orders_executed: int
    top_bottleneck_name: str
    top_bottleneck_count: int
    shadow_total_logged: int
    shadow_open_count: int
    shadow_closed_count: int
    raw_shadow_win_rate_pct: Optional[float]
    human_trade_shadow_win_rate_pct: Optional[float]
    human_avoid_shadow_win_rate_pct: Optional[float]
    chain_rejected_shadow_win_rate_pct: Optional[float]
    journal_open_count: int
    journal_closed_count: int
    journal_realized_win_rate_pct: Optional[float]
    journal_cumulative_pnl_inr: float
    graduation_trades_logged: int
    graduation_trades_target: int
    graduation_sla_ok: bool


def build_shadow_id(scan_date: str, symbol: str, strategy: str, short_strike: float) -> str:
    return f"{scan_date}_{symbol.strip().upper()}_{strategy.strip().upper()}_{short_strike:.2f}"


def estimate_target_nse_expiry(scan_date_str: str, target_dte: int = 35) -> str:
    """
    Approximates the NSE F&O monthly expiry (last Thursday of the target month)
    around scan_date + target_dte, overwritten later if Dhan chain supplies exact expiry.
    """
    base_dt = datetime.date.fromisoformat(scan_date_str)
    approx_dt = base_dt + datetime.timedelta(days=target_dte)

    def _last_thursday(year: int, month: int) -> datetime.date:
        last_day = calendar.monthrange(year, month)[1]
        d = datetime.date(year, month, last_day)
        offset = (d.weekday() - 3) % 7  # Thursday == 3
        return d - datetime.timedelta(days=offset)

    expiry = _last_thursday(approx_dt.year, approx_dt.month)
    if (expiry - base_dt).days < 20:
        next_month = 1 if approx_dt.month == 12 else approx_dt.month + 1
        next_year = approx_dt.year + 1 if approx_dt.month == 12 else approx_dt.year
        expiry = _last_thursday(next_year, next_month)
    return expiry.isoformat()


def build_shadow_record_from_setup(setup: CandidateSetup) -> ShadowOutcomeRecord:
    return ShadowOutcomeRecord(
        shadow_id=build_shadow_id(setup.scan_date, setup.symbol, setup.strategy, setup.short_strike),
        scan_date=setup.scan_date,
        symbol=setup.symbol.strip().upper(),
        sector=setup.sector.strip().upper(),
        strategy=setup.strategy.strip().upper(),
        setup_tier=setup.setup_tier.strip(),
        spot_close=float(setup.spot_close),
        short_strike=float(setup.short_strike),
        hedge_strike=float(setup.hedge_strike),
        est_net_credit=float(setup.est_net_credit),
        est_yield_pct=float(setup.est_yield_pct),
        target_expiry=estimate_target_nse_expiry(setup.scan_date),
    )


def grade_shadow_outcome(
    record: ShadowOutcomeRecord,
    window_df: pd.DataFrame,
    as_of_date_str: str,
) -> ShadowOutcomeRecord:
    """
    Pure counterfactual grader for an OPEN shadow setup once target_expiry <= as_of_date_str.
    - BEAR_CALL_SPREAD: SHADOW_LOSS if any close >= short_strike during window, else SHADOW_WIN.
    - BULL_PUT_SPREAD: SHADOW_LOSS if any close <= short_strike during window, else SHADOW_WIN.
    """
    if record.status.upper() != "OPEN":
        return record
    if as_of_date_str < record.target_expiry:
        return record
    if window_df is None or window_df.empty:
        return record

    df = window_df.copy()
    if "DateStr" in df.columns:
        df = df[(df["DateStr"] > record.scan_date) & (df["DateStr"] <= record.target_expiry)]
    if df.empty:
        return record

    is_call = record.strategy.upper() == "BEAR_CALL_SPREAD"
    if is_call:
        extreme_px = float(df["Close"].max())
        breached = extreme_px >= record.short_strike
    else:
        extreme_px = float(df["Close"].min())
        breached = extreme_px <= record.short_strike

    final_close = float(df["Close"].iloc[-1])
    record.status = "CLOSED"
    record.evaluated_date = as_of_date_str
    record.extreme_underlying_px = f"{extreme_px:.2f}"
    record.final_close_px = f"{final_close:.2f}"
    record.shadow_outcome = "SHADOW_LOSS" if breached else "SHADOW_WIN"
    return record


def _safe_win_rate(records: List[ShadowOutcomeRecord]) -> Optional[float]:
    closed = [r for r in records if r.status.upper() == "CLOSED" and r.shadow_outcome in ("SHADOW_WIN", "SHADOW_LOSS")]
    if not closed:
        return None
    wins = sum(1 for r in closed if r.shadow_outcome == "SHADOW_WIN")
    return round((wins / len(closed)) * 100.0, 1)


def compute_weekly_audit_summary(
    telemetry_runs: List[TelemetryRunRecord],
    shadow_records: List[ShadowOutcomeRecord],
    journal_records: List[FillRecord],
    as_of_date_str: str,
    lookback_days: int = 7,
) -> WeeklyAuditSummary:
    as_of_dt = datetime.date.fromisoformat(as_of_date_str)
    start_dt = as_of_dt - datetime.timedelta(days=lookback_days)
    start_str = start_dt.isoformat()

    recent_runs = [r for r in telemetry_runs if start_str <= r.run_date_ist <= as_of_date_str]
    eod_runs = [r for r in recent_runs if r.workflow_name == "eod_scan"]
    morning_runs = [r for r in recent_runs if r.workflow_name == "morning_execute"]

    if recent_runs:
        avg_delay = round(sum(r.trigger_delay_sec for r in recent_runs) / len(recent_runs), 1)
        max_delay = max(r.trigger_delay_sec for r in recent_runs)
    else:
        avg_delay = 0.0
        max_delay = 0

    avg_health = (
        round(sum(r.universe_fetched_pct for r in eod_runs) / len(eod_runs), 1)
        if eod_runs
        else 100.0
    )

    bottleneck_totals = {
        "DROP_EMA_TREND": sum(r.drop_ema_trend for r in recent_runs),
        "DROP_SWING_PIVOT": sum(r.drop_swing_pivot for r in recent_runs),
        "DROP_BREACH_FILTER": sum(r.drop_breach_filter for r in recent_runs),
        "DROP_EARNINGS_10D": sum(r.drop_earnings_10d for r in recent_runs),
        "DROP_SECTOR_CAP": sum(r.drop_sector_cap for r in recent_runs),
        "DROP_OI_LT_500": sum(r.drop_oi_lt_500 for r in recent_runs),
        "DROP_SPREAD_GT_12PCT": sum(r.drop_spread_gt_12pct for r in recent_runs),
        "DROP_RISK_GT_55K": sum(r.drop_risk_gt_55k for r in recent_runs),
    }
    top_b_name, top_b_count = max(bottleneck_totals.items(), key=lambda kv: kv[1])
    if top_b_count == 0:
        top_b_name = "NONE"

    closed_shadows = [r for r in shadow_records if r.status.upper() == "CLOSED"]
    open_shadows = [r for r in shadow_records if r.status.upper() == "OPEN"]

    human_trade_shadows = [r for r in closed_shadows if r.operator_action == "TRADE"]
    human_avoid_shadows = [r for r in closed_shadows if r.operator_action == "AVOID"]
    chain_rejected_shadows = [
        r for r in closed_shadows
        if r.operator_action == "TRADE" and r.morning_gate_result.startswith("SKIP_")
    ]

    open_journal = [j for j in journal_records if j.status.upper() == "OPEN"]
    closed_journal = [j for j in journal_records if j.status.upper() == "CLOSED"]
    cum_pnl = 0.0
    closed_wins = 0
    for j in closed_journal:
        try:
            pnl = float(j.net_pnl_inr) if j.net_pnl_inr else 0.0
        except ValueError:
            pnl = 0.0
        cum_pnl += pnl
        if pnl > 0:
            closed_wins += 1

    realized_win_rate = round((closed_wins / len(closed_journal)) * 100.0, 1) if closed_journal else None
    total_trades_logged = len(journal_records)
    sla_ok = (max_delay < 60) and (avg_health >= 95.0)

    return WeeklyAuditSummary(
        report_date_ist=as_of_date_str,
        window_start_ist=start_str,
        weekly_eod_runs=len(eod_runs),
        weekly_morning_runs=len(morning_runs),
        avg_trigger_delay_sec=avg_delay,
        max_trigger_delay_sec=max_delay,
        avg_universe_health_pct=avg_health,
        weekly_candidates_output=sum(r.candidates_output for r in eod_runs),
        weekly_morning_approved=sum(r.morning_approved_count for r in morning_runs),
        weekly_orders_executed=sum(r.orders_executed for r in morning_runs),
        top_bottleneck_name=top_b_name,
        top_bottleneck_count=top_b_count,
        shadow_total_logged=len(shadow_records),
        shadow_open_count=len(open_shadows),
        shadow_closed_count=len(closed_shadows),
        raw_shadow_win_rate_pct=_safe_win_rate(closed_shadows),
        human_trade_shadow_win_rate_pct=_safe_win_rate(human_trade_shadows),
        human_avoid_shadow_win_rate_pct=_safe_win_rate(human_avoid_shadows),
        chain_rejected_shadow_win_rate_pct=_safe_win_rate(chain_rejected_shadows),
        journal_open_count=len(open_journal),
        journal_closed_count=len(closed_journal),
        journal_realized_win_rate_pct=realized_win_rate,
        journal_cumulative_pnl_inr=round(cum_pnl, 2),
        graduation_trades_logged=total_trades_logged,
        graduation_trades_target=15,
        graduation_sla_ok=sla_ok,
    )


def _fmt_pct(val: Optional[float]) -> str:
    return f"{val:.1f}%" if val is not None else "N/A (0 closed)"


def render_weekly_markdown_report(summary: WeeklyAuditSummary) -> str:
    lines = [
        f"# Weekly System & Alpha Audit ({summary.report_date_ist})",
        f"**Window:** `{summary.window_start_ist}` to `{summary.report_date_ist}` (IST)",
        "",
        "## 1. Operational & Scheduler SLAs",
        f"- **EOD / Morning Runs:** {summary.weekly_eod_runs} EOD scans, {summary.weekly_morning_runs} Morning executions",
        f"- **Cron Trigger Delay:** Avg `{summary.avg_trigger_delay_sec}s` | Max `{summary.max_trigger_delay_sec}s` (Target `< 60s`)",
        f"- **Universe Data Health:** Avg `{summary.avg_universe_health_pct}%` (Target `>= 95.0%`)",
        "",
        "## 2. Weekly Funnel & Top Bottleneck",
        f"- **EOD Candidates Output:** {summary.weekly_candidates_output}",
        f"- **Morning Approved (`TRADE`):** {summary.weekly_morning_approved}",
        f"- **Orders Executed:** {summary.weekly_orders_executed}",
        f"- **Top Rejection Bottleneck:** `{summary.top_bottleneck_name}` ({summary.top_bottleneck_count} rejections)",
        "",
        "## 3. Counterfactual Shadow Alpha Check (All-Time)",
        f"- **Shadow Setups Tracked:** {summary.shadow_total_logged} total ({summary.shadow_open_count} OPEN, {summary.shadow_closed_count} CLOSED)",
        f"- **Raw Scanner Shadow Win Rate:** {_fmt_pct(summary.raw_shadow_win_rate_pct)}",
        f"- **Human `TRADE` Shadow Win Rate:** {_fmt_pct(summary.human_trade_shadow_win_rate_pct)}",
        f"- **Human `AVOID` Shadow Win Rate:** {_fmt_pct(summary.human_avoid_shadow_win_rate_pct)}",
        f"- **Chain-Rejected (`SKIP_*`) Shadow Win Rate:** {_fmt_pct(summary.chain_rejected_shadow_win_rate_pct)}",
        "",
        "## 4. Trading Journal & Pre-Live Graduation Progress",
        f"- **Journal Positions:** {summary.journal_open_count} OPEN, {summary.journal_closed_count} CLOSED",
        f"- **Realized Win Rate:** {_fmt_pct(summary.journal_realized_win_rate_pct)}",
        f"- **Cumulative Net PnL:** ₹{summary.journal_cumulative_pnl_inr:,.2f}",
        f"- **Pre-Live Graduation Gate:** {summary.graduation_trades_logged}/{summary.graduation_trades_target} simulated trades | SLA Healthy: `{'YES' if summary.graduation_sla_ok else 'CHECK'}`",
        "",
    ]
    return "\n".join(lines)


def render_weekly_ntfy_bullets(summary: WeeklyAuditSummary) -> str:
    bullets = [
        f"• Runs & SLA: {summary.weekly_eod_runs} EOD / {summary.weekly_morning_runs} AM | Max delay {summary.max_trigger_delay_sec}s | Health {summary.avg_universe_health_pct}%",
        f"• Funnel: {summary.weekly_candidates_output} EOD -> {summary.weekly_morning_approved} TRADE -> {summary.weekly_orders_executed} Filled",
        f"• Top Bottleneck: {summary.top_bottleneck_name} ({summary.top_bottleneck_count})",
        f"• Shadow Win Rate: Raw {_fmt_pct(summary.raw_shadow_win_rate_pct)} vs TRADE {_fmt_pct(summary.human_trade_shadow_win_rate_pct)} vs AVOID {_fmt_pct(summary.human_avoid_shadow_win_rate_pct)}",
        f"• Graduation: {summary.graduation_trades_logged}/{summary.graduation_trades_target} trades | Net PnL ₹{summary.journal_cumulative_pnl_inr:,.0f}",
    ]
    return "\n".join(bullets)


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
