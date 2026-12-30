import datetime
import time
import pytz
from adapters.broker_dhan import DhanBrokerAdapter
from adapters.notifier_ntfy import NtfyNotifier
from adapters.storage_csv import CsvStorageAdapter
from config import DRY_RUN, MORNING_CUTOFF_HOUR, MORNING_CUTOFF_MINUTE
from core.lifecycle_rules import build_fill_record
from core.risk_sizer import (
    build_idempotency_key,
    check_portfolio_eligibility,
    validate_and_size_spread,
)
from core.telemetry import TelemetryRunRecord, build_shadow_id


def run_morning_execute(
    broker: DhanBrokerAdapter | None = None,
    storage: CsvStorageAdapter | None = None,
    notifier: NtfyNotifier | None = None,
    now_ist: datetime.datetime | None = None,
    enforce_cutoff: bool = True,
) -> list[str]:
    start_monotonic = time.monotonic()
    broker = broker or DhanBrokerAdapter(dry_run=DRY_RUN)
    storage = storage or CsvStorageAdapter()
    notifier = notifier or NtfyNotifier()

    ist = pytz.timezone("Asia/Kolkata")
    now_ist = now_ist or datetime.datetime.now(ist)
    today_dt = now_ist.date()
    today_str = today_dt.strftime("%Y-%m-%d")
    scheduled_ist = now_ist.replace(hour=9, minute=25, second=0, microsecond=0)
    trigger_delay_sec = max(0, int((now_ist - scheduled_ist).total_seconds()))

    print(f"=== Morning Execution Started ({now_ist.strftime('%Y-%m-%d %H:%M IST')} | DRY_RUN={broker.dry_run}) ===")

    # 1. Cron drift guard: refuse new entries after 10:45 AM IST
    if enforce_cutoff and (
        now_ist.hour > MORNING_CUTOFF_HOUR
        or (now_ist.hour == MORNING_CUTOFF_HOUR and now_ist.minute > MORNING_CUTOFF_MINUTE)
    ):
        msg = (
            f"Morning executor triggered late at {now_ist.strftime('%H:%M IST')} "
            f"(cutoff {MORNING_CUTOFF_HOUR}:{MORNING_CUTOFF_MINUTE:02d} IST). Skipping entries."
        )
        print(f"[CUTOFF GUARD] {msg}")
        notifier.send(title="Morning Execution Skipped (Late Cron)", message=msg, priority=4, tags="warning")
        return []

    # 2. Capture all queue rows (PENDING, AVOID, TRADE) for shadow outcome syncing, then read approved TRADE rows
    all_queue_rows = storage.read_all_queue_rows()
    shadow_updates: dict[str, dict[str, str]] = {}
    for q_row in all_queue_rows:
        try:
            s_strike = float(q_row.get("Short_Strike", "0"))
        except ValueError:
            continue
        sid = build_shadow_id(
            scan_date=q_row.get("Scan_Date", ""),
            symbol=q_row.get("Symbol", ""),
            strategy=q_row.get("Strategy", ""),
            short_strike=s_strike,
        )
        act = q_row.get("Action", "PENDING").upper()
        if act == "AVOID":
            shadow_updates[sid] = {"operator_action": "AVOID", "morning_gate_result": "HUMAN_AVOID"}
        elif act == "PENDING":
            shadow_updates[sid] = {"operator_action": "EXPIRED_PENDING", "morning_gate_result": "UNREVIEWED_PENDING"}
        elif act == "TRADE":
            shadow_updates[sid] = {"operator_action": "TRADE", "morning_gate_result": "APPROVED_PENDING_GATE"}

    approved_rows, parse_warnings = storage.read_approved_queue_rows()
    for w in parse_warnings:
        print(f"[CSV WARNING] {w}")

    if not approved_rows:
        print("No approved TRADE rows found in review queue.")
        if parse_warnings:
            notifier.send(
                title="Morning Queue Parse Warnings (0 Trades Executed)",
                message="\n".join(parse_warnings),
                priority=4,
                tags="warning",
            )
        storage.update_shadow_morning_decisions(shadow_updates)
        storage.clear_review_queue()
        storage.append_telemetry_run(
            TelemetryRunRecord(
                run_date_ist=today_str,
                workflow_name="morning_execute",
                trigger_delay_sec=trigger_delay_sec,
                runtime_sec=round(time.monotonic() - start_monotonic, 2),
                morning_approved_count=0,
                orders_executed=0,
            )
        )
        return []

    # 3. Load current journal positions (for max 5 slots / max 2 sector caps) & idempotency ledger
    journal_records = storage.load_journal_records()
    open_records = [r for r in journal_records if r.status.upper() == "OPEN"]
    open_symbols = [r.symbol for r in open_records]
    sector_counts: dict[str, int] = {}
    for r in open_records:
        sector_counts[r.sector] = sector_counts.get(r.sector, 0) + 1

    recorded_keys = storage.get_recorded_idempotency_keys()

    # 4. Connect to DhanHQ (mint fresh 24-hr token via TOTP)
    broker.connect()

    executed_summaries: list[str] = []
    skipped_reasons: list[str] = list(parse_warnings)
    drop_sector_cap = 0
    drop_oi_lt_500 = 0
    drop_spread_gt_12pct = 0
    drop_risk_gt_55k = 0

    for row in approved_rows:
        scan_date = row.get("Scan_Date", "").strip()
        sym = row["Symbol"].strip().upper()
        sector = (row.get("Sector") or "UNCLASSIFIED").strip().upper()
        strategy = row["Strategy"].strip().upper()
        tier = row.get("Setup_Tier", "TIER_B_POST_PIVOT").strip()
        conviction = row.get("Conviction_1_to_5", "").strip()
        target_short = float(row["Short_Strike"])
        target_hedge = float(row["Hedge_Strike"])
        sid = build_shadow_id(scan_date, sym, strategy, target_short)

        # Portfolio & sector concentration gate
        eligible, elig_msg = check_portfolio_eligibility(sym, sector, open_symbols, sector_counts)
        if not eligible:
            print(f"[SKIP PORTFOLIO] {elig_msg}")
            skipped_reasons.append(elig_msg)
            if "sector" in elig_msg.lower():
                drop_sector_cap += 1
                shadow_updates[sid] = {"operator_action": "TRADE", "morning_gate_result": "SKIP_SECTOR_CAP"}
            else:
                shadow_updates[sid] = {"operator_action": "TRADE", "morning_gate_result": "SKIP_PORTFOLIO_CAP"}
            continue

        try:
            under_id, lot_size = broker.get_underlying_and_lot_info(sym)
            expiry, dte = broker.select_target_expiry(under_id, today_dt)
            is_call = strategy == "BEAR_CALL_SPREAD"
            chain_quotes = broker.fetch_option_chain_quotes(sym, under_id, expiry, is_call=is_call)
        except Exception as exc:
            err_msg = f"{sym}: Broker chain/expiry fetch failed ({exc})"
            print(f"[SKIP BROKER] {err_msg}")
            skipped_reasons.append(err_msg)
            shadow_updates[sid] = {"operator_action": "TRADE", "morning_gate_result": "SKIP_BROKER_ERROR"}
            continue

        # Stage 2 live option-chain liquidity, yield >= 8.0%, and 1-lot <= ₹55k risk gate
        plan, plan_msg = validate_and_size_spread(
            trade_date=today_str,
            symbol=sym,
            sector=sector,
            strategy=strategy,
            tier=tier,
            expiry=expiry,
            dte=dte,
            lot_size=lot_size,
            target_short_strike=target_short,
            target_hedge_strike=target_hedge,
            chain_quotes=chain_quotes,
            conviction=conviction,
        )
        if plan is None:
            print(f"[SKIP GATE] {plan_msg}")
            skipped_reasons.append(plan_msg)
            lower_msg = plan_msg.lower()
            if "oi" in lower_msg:
                drop_oi_lt_500 += 1
                gate_tag = "SKIP_OI_LT_500"
            elif "spread" in lower_msg or "bid-ask" in lower_msg or "bid/ask" in lower_msg:
                drop_spread_gt_12pct += 1
                gate_tag = "SKIP_SPREAD_GT_12PCT"
            elif "risk" in lower_msg or "55,000" in lower_msg or "55000" in lower_msg:
                drop_risk_gt_55k += 1
                gate_tag = "SKIP_RISK_GT_55K"
            else:
                gate_tag = "SKIP_YIELD_OR_CHAIN"
            shadow_updates[sid] = {
                "operator_action": "TRADE",
                "morning_gate_result": gate_tag,
                "target_expiry": expiry,
            }
            continue

        # Idempotency check before firing any live order
        if plan.idempotency_key in recorded_keys:
            dup_msg = f"{sym}: Duplicate order blocked by idempotency ledger ({plan.idempotency_key})."
            print(f"[SKIP DUPLICATE] {dup_msg}")
            skipped_reasons.append(dup_msg)
            shadow_updates[sid] = {
                "operator_action": "TRADE",
                "morning_gate_result": "SKIP_DUPLICATE",
                "target_expiry": expiry,
            }
            continue

        # 5. Place hedge-first spread orders & audit fills 15s later
        exec_res = broker.execute_hedge_first_spread(plan)
        h_status = str(exec_res["hedge_status"])
        s_status = str(exec_res["short_status"])
        h_fill = float(exec_res["hedge_fill_px"])
        s_fill = float(exec_res["short_fill_px"])
        orphan = bool(exec_res["orphan_warning"])

        both_filled = h_status in ("TRADED", "DRY_RUN_FILLED") and s_status in ("TRADED", "DRY_RUN_FILLED")

        storage.append_ledger_entry({
            "Idempotency_Key": plan.idempotency_key,
            "Timestamp_IST": now_ist.strftime("%Y-%m-%d %H:%M:%S"),
            "Symbol": plan.symbol,
            "Strategy": plan.strategy,
            "Short_SecID": plan.short_sec_id,
            "Hedge_SecID": plan.hedge_sec_id,
            "Qty": str(plan.qty),
            "Hedge_Order_Status": h_status,
            "Short_Order_Status": s_status,
            "Reconciled_To_Journal": "YES" if both_filled else "NO",
        })
        recorded_keys.add(plan.idempotency_key)

        if orphan:
            shadow_updates[sid] = {
                "operator_action": "TRADE",
                "morning_gate_result": "ORPHAN_WARNING",
                "target_expiry": expiry,
            }
            notifier.send(
                title=f"URGENT ORPHAN FILL: {plan.symbol}",
                message=(
                    f"Leg mismatch on {plan.symbol} ({plan.short_strike}/{plan.hedge_strike})!\n"
                    f"Hedge ({plan.hedge_sec_id}): {h_status} | Short ({plan.short_sec_id}): {s_status}\n"
                    f"Check Dhan app immediately!"
                ),
                priority=5,
                tags="rotating_light",
            )
            continue

        if both_filled:
            fill_rec = build_fill_record(
                entry_date=today_str,
                symbol=plan.symbol,
                sector=plan.sector,
                tier=plan.tier,
                strategy=plan.strategy,
                expiry=plan.expiry,
                lots=plan.lots,
                qty=plan.qty,
                short_strike=plan.short_strike,
                short_sec_id=plan.short_sec_id,
                hedge_strike=plan.hedge_strike,
                hedge_sec_id=plan.hedge_sec_id,
                short_fill_px=s_fill,
                hedge_fill_px=h_fill,
                conviction=plan.conviction,
            )
            journal_records.append(fill_rec)
            open_symbols.append(plan.symbol)
            sector_counts[plan.sector] = sector_counts.get(plan.sector, 0) + 1
            shadow_updates[sid] = {
                "operator_action": "TRADE",
                "morning_gate_result": "EXECUTED",
                "target_expiry": expiry,
            }

            summary = (
                f"• {plan.symbol} ({plan.strategy[:9]} | {plan.expiry}): "
                f"{plan.short_strike}/{plan.hedge_strike} x {plan.qty} qty | "
                f"Net Cr ₹{fill_rec.actual_net_credit} ({fill_rec.actual_yield_pct}%) | "
                f"Max Risk ₹{fill_rec.actual_max_risk_inr:,.0f}"
            )
            executed_summaries.append(summary)
            print(f"[FILLED] {summary}")
        else:
            shadow_updates[sid] = {
                "operator_action": "TRADE",
                "morning_gate_result": "ORDER_NOT_FILLED",
                "target_expiry": expiry,
            }
            skipped_reasons.append(f"{plan.symbol}: Orders not fully traded (Hedge={h_status}, Short={s_status}).")

    # 6. Persist updated journal, sync shadow decisions, clear review queue & log morning funnel telemetry
    storage.save_journal_records(journal_records)
    storage.update_shadow_morning_decisions(shadow_updates)
    storage.clear_review_queue()
    storage.append_telemetry_run(
        TelemetryRunRecord(
            run_date_ist=today_str,
            workflow_name="morning_execute",
            trigger_delay_sec=trigger_delay_sec,
            runtime_sec=round(time.monotonic() - start_monotonic, 2),
            drop_sector_cap=drop_sector_cap,
            morning_approved_count=len(approved_rows),
            drop_oi_lt_500=drop_oi_lt_500,
            drop_spread_gt_12pct=drop_spread_gt_12pct,
            drop_risk_gt_55k=drop_risk_gt_55k,
            orders_executed=len(executed_summaries),
        )
    )

    # 7. Send consolidated morning execution report via ntfy.sh
    mode_tag = "[DRY RUN] " if broker.dry_run else ""
    if executed_summaries or skipped_reasons:
        body_parts = []
        if executed_summaries:
            body_parts.append("Executed Spreads:\n" + "\n".join(executed_summaries))
        if skipped_reasons:
            body_parts.append("Skipped / Warnings:\n" + "\n".join(f"- {r}" for r in skipped_reasons))
        notifier.send(
            title=f"{mode_tag}Morning Execution: {len(executed_summaries)} Filled, {len(skipped_reasons)} Skipped",
            message="\n\n".join(body_parts),
            priority=4 if executed_summaries else 3,
            tags="moneybag,white_check_mark",
        )

    print(f"=== Morning Execution Complete: {len(executed_summaries)} spreads filled ===")
    return executed_summaries


if __name__ == "__main__":
    run_morning_execute()
