import datetime
from dataclasses import replace
from typing import Dict, List, Optional, Tuple
from config import EXPIRY_EXIT_DAYS, PROFIT_TAKE_PCT
from core.models import FillRecord, LifecycleAlert


def calculate_target_exit_debit(entry_credit: float, profit_take_pct: float = PROFIT_TAKE_PCT) -> float:
    """Returns the max buyback debit corresponding to capturing profit_take_pct of entry credit."""
    keep_fraction = max(0.0, (100.0 - profit_take_pct) / 100.0)
    return round(entry_credit * keep_fraction, 2)


def build_fill_record(
    entry_date: str,
    symbol: str,
    sector: str,
    tier: str,
    strategy: str,
    expiry: str,
    lots: int,
    qty: int,
    short_strike: float,
    short_sec_id: str,
    hedge_strike: float,
    hedge_sec_id: str,
    short_fill_px: float,
    hedge_fill_px: float,
    conviction: str = "",
) -> FillRecord:
    """Constructs a validated FillRecord from actual broker leg fill prices."""
    act_credit = round(short_fill_px - hedge_fill_px, 2)
    width = round(abs(short_strike - hedge_strike), 4)
    act_yield = round((act_credit / width) * 100.0, 2) if width > 0 else 0.0
    act_risk = round((width - act_credit) * qty, 2)
    target_exit = calculate_target_exit_debit(act_credit)
    t_minus_4 = (datetime.date.fromisoformat(expiry) - datetime.timedelta(days=EXPIRY_EXIT_DAYS)).strftime("%Y-%m-%d")

    return FillRecord(
        entry_date=entry_date,
        symbol=symbol.strip().upper(),
        sector=sector.strip().upper() or "UNCLASSIFIED",
        tier=tier,
        strategy=strategy.strip().upper(),
        expiry=expiry,
        t_minus_4_alert=t_minus_4,
        lots=lots,
        qty=qty,
        short_strike=short_strike,
        short_sec_id=str(short_sec_id),
        hedge_strike=hedge_strike,
        hedge_sec_id=str(hedge_sec_id),
        actual_short_fill=round(short_fill_px, 2),
        actual_hedge_fill=round(hedge_fill_px, 2),
        actual_net_credit=act_credit,
        actual_yield_pct=act_yield,
        actual_max_risk_inr=act_risk,
        target_75pct_exit_debit=target_exit,
        conviction_1_to_5=conviction,
        status="OPEN",
    )


def evaluate_open_spread(
    record: FillRecord,
    today: datetime.date,
    live_positions_by_sec_id: Dict[str, dict],
    today_exit_fills_by_sec_id: Optional[Dict[str, float]] = None,
) -> Tuple[FillRecord, List[LifecycleAlert]]:
    """
    Evaluates a single OPEN journal spread against live broker positions and exit fills:
    1. If both legs now show netQty == 0 (closed by user on Dhan), reconciles Exit_Date, Exit_Debit, and Net_PnL_INR.
    2. Otherwise checks T-4 expiry delivery warning and 75% profit-take target.
    """
    if record.status.strip().upper() != "OPEN":
        return record, []

    alerts: List[LifecycleAlert] = []
    s_pos = live_positions_by_sec_id.get(str(record.short_sec_id))
    h_pos = live_positions_by_sec_id.get(str(record.hedge_sec_id))

    s_net_qty = int(s_pos.get("netQty", 0)) if s_pos else 0
    h_net_qty = int(h_pos.get("netQty", 0)) if h_pos else 0

    # --- 1. AUTOMATED JOURNAL EXIT RECONCILIATION ---
    # Triggered when position entries exist for today with netQty == 0, or explicit exit fills are recorded
    exit_fills = today_exit_fills_by_sec_id or {}
    both_legs_flat_today = (s_pos is not None and h_pos is not None and s_net_qty == 0 and h_net_qty == 0)
    both_legs_in_exit_fills = (str(record.short_sec_id) in exit_fills and str(record.hedge_sec_id) in exit_fills)

    if both_legs_flat_today or both_legs_in_exit_fills:
        if both_legs_in_exit_fills:
            s_buyback = float(exit_fills[str(record.short_sec_id)])
            h_sellback = float(exit_fills[str(record.hedge_sec_id)])
            exit_debit = round(s_buyback - h_sellback, 2)
            net_pnl = round((record.actual_net_credit - exit_debit) * record.qty, 2)
        else:
            # Fallback to broker realizedProfit sum on the flat intraday/closed positions
            realized = float(s_pos.get("realizedProfit", 0.0)) + float(h_pos.get("realizedProfit", 0.0))
            net_pnl = round(realized, 2)
            exit_debit = round(record.actual_net_credit - (net_pnl / record.qty), 2) if record.qty > 0 else 0.0

        reason = "TARGET_75_PCT" if exit_debit <= record.target_75pct_exit_debit else "MANUAL_OR_EXPIRY_EXIT"
        closed_rec = replace(
            record,
            status="CLOSED",
            exit_date=today.strftime("%Y-%m-%d"),
            exit_debit=str(exit_debit),
            net_pnl_inr=str(net_pnl),
            exit_reason=reason,
        )
        alerts.append(
            LifecycleAlert(
                symbol=record.symbol,
                alert_type="AUTO_RECONCILED_CLOSE",
                urgent=False,
                message=(
                    f"[CLOSED & LOGGED] {record.symbol} ({record.short_strike}/{record.hedge_strike}): "
                    f"Exit Debit ₹{exit_debit} | Net P&L ₹{net_pnl:+,.2f} ({reason})"
                ),
                details={"exit_debit": exit_debit, "net_pnl_inr": net_pnl, "reason": reason},
            )
        )
        return closed_rec, alerts

    # --- 2. EXPIRY T-4 DELIVERY MARGIN GUARDRAIL ---
    exp_dt = datetime.date.fromisoformat(record.expiry)
    dte = (exp_dt - today).days
    if dte <= EXPIRY_EXIT_DAYS:
        alerts.append(
            LifecycleAlert(
                symbol=record.symbol,
                alert_type="EXPIRY_T_MINUS_4",
                urgent=True,
                message=(
                    f"[EXPIRY T-{dte}d] {record.symbol} expires {record.expiry}! "
                    f"Square off spread before physical delivery margin spike."
                ),
                details={"dte": dte, "expiry": record.expiry},
            )
        )

    # --- 3. 75% PROFIT TARGET WATCH ---
    if s_pos and h_pos and record.qty > 0:
        net_mtm = float(s_pos.get("unrealizedProfit", 0.0)) + float(h_pos.get("unrealizedProfit", 0.0))
        curr_buyback_debit = round(record.actual_net_credit - (net_mtm / record.qty), 2)
        captured_pct = (
            round(((record.actual_net_credit - curr_buyback_debit) / record.actual_net_credit) * 100.0, 1)
            if record.actual_net_credit > 0
            else 0.0
        )
        if curr_buyback_debit <= record.target_75pct_exit_debit:
            alerts.append(
                LifecycleAlert(
                    symbol=record.symbol,
                    alert_type="PROFIT_75_PCT",
                    urgent=False,
                    message=(
                        f"[75% PROFIT TARGET HIT] {record.symbol} ({record.short_strike}/{record.hedge_strike}): "
                        f"Current Debit ₹{curr_buyback_debit} <= Target ₹{record.target_75pct_exit_debit} "
                        f"({captured_pct}% profit captured)!"
                    ),
                    details={"curr_buyback_debit": curr_buyback_debit, "captured_pct": captured_pct},
                )
            )

    return record, alerts
