import csv
import os
from dataclasses import asdict
from typing import Dict, List, Tuple
from config import JOURNAL_CSV, ORDER_LEDGER_CSV, REVIEW_QUEUE_CSV
from core.models import CandidateSetup, FillRecord
from core.telemetry import TelemetryRunRecord

TELEMETRY_CSV = "data/telemetry_runs.csv"

QUEUE_COLUMNS = [
    "Scan_Date", "Symbol", "Sector", "Strategy", "Setup_Tier", "Rejection",
    "Spot_Close", "Short_Strike", "Hedge_Strike", "Est_Net_Credit",
    "Est_Yield_%", "Avg_Turnover_Cr", "Action", "Conviction_1_to_5", "Notes",
]

LEDGER_COLUMNS = [
    "Idempotency_Key", "Timestamp_IST", "Symbol", "Strategy",
    "Short_SecID", "Hedge_SecID", "Qty",
    "Hedge_Order_Status", "Short_Order_Status", "Reconciled_To_Journal",
]

JOURNAL_COLUMNS = [
    "Entry_Date", "Symbol", "Sector", "Tier", "Strategy", "Expiry", "T_Minus_4_Alert",
    "Lots", "Qty", "Short_Strike", "Short_SecID", "Hedge_Strike", "Hedge_SecID",
    "Actual_Short_Fill", "Actual_Hedge_Fill", "Actual_Net_Credit", "Actual_Yield_%",
    "Actual_Max_Risk_INR", "Target_75Pct_Exit_Debit", "Conviction_1_to_5",
    "Status", "Exit_Date", "Exit_Debit", "Net_PnL_INR", "Exit_Reason",
]

TELEMETRY_COLUMNS = [
    "run_date_ist", "workflow_name", "trigger_delay_sec", "runtime_sec",
    "universe_total", "universe_fetched_pct", "drop_ema_trend", "drop_swing_pivot",
    "drop_breach_filter", "drop_earnings_10d", "drop_sector_cap", "candidates_output",
    "morning_approved_count", "drop_oi_lt_500", "drop_spread_gt_12pct",
    "drop_risk_gt_55k", "orders_executed",
]

ALLOWED_ACTIONS = {"PENDING", "TRADE", "AVOID"}


class CsvStorageAdapter:
    """Sanitizing CSV repository for review queue, idempotency order ledger, trade journal, and telemetry."""

    def __init__(
        self,
        queue_path: str = REVIEW_QUEUE_CSV,
        ledger_path: str = ORDER_LEDGER_CSV,
        journal_path: str = JOURNAL_CSV,
        telemetry_path: str = TELEMETRY_CSV,
    ):
        self.queue_path = queue_path
        self.ledger_path = ledger_path
        self.journal_path = journal_path
        self.telemetry_path = telemetry_path

    def ensure_files_exist(self) -> None:
        for path, cols in [
            (self.queue_path, QUEUE_COLUMNS),
            (self.ledger_path, LEDGER_COLUMNS),
            (self.journal_path, JOURNAL_COLUMNS),
            (self.telemetry_path, TELEMETRY_COLUMNS),
        ]:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            if not os.path.exists(path) or os.path.getsize(path) == 0:
                with open(path, "w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=cols)
                    writer.writeheader()

    # --- 1. REVIEW QUEUE OPERATIONS ---

    def write_review_queue(self, candidates: List[CandidateSetup]) -> None:
        self.ensure_files_exist()
        with open(self.queue_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=QUEUE_COLUMNS)
            writer.writeheader()
            for c in candidates:
                writer.writerow({
                    "Scan_Date": c.scan_date,
                    "Symbol": c.symbol,
                    "Sector": c.sector,
                    "Strategy": c.strategy,
                    "Setup_Tier": c.setup_tier,
                    "Rejection": c.rejection,
                    "Spot_Close": c.spot_close,
                    "Short_Strike": c.short_strike,
                    "Hedge_Strike": c.hedge_strike,
                    "Est_Net_Credit": c.est_net_credit,
                    "Est_Yield_%": c.est_yield_pct,
                    "Avg_Turnover_Cr": c.avg_daily_turnover_cr,
                    "Action": c.action,
                    "Conviction_1_to_5": c.conviction_1_to_5,
                    "Notes": c.notes,
                })

    def clear_review_queue(self) -> None:
        self.write_review_queue([])

    def read_approved_queue_rows(self) -> Tuple[List[Dict[str, str]], List[str]]:
        """
        Reads daily_review_queue.csv safely, tolerating mobile-editing whitespace/blank lines.
        Returns (approved_trade_rows, parse_warnings).
        """
        self.ensure_files_exist()
        approved: List[Dict[str, str]] = []
        warnings: List[str] = []

        with open(self.queue_path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for line_num, raw_row in enumerate(reader, start=2):
                if not raw_row or all((v is None or str(v).strip() == "") for v in raw_row.values()):
                    continue

                if None in raw_row and raw_row[None]:
                    warnings.append(f"Row {line_num}: Extra comma detected; skipping malformed row.")
                    continue

                row = {str(k).strip(): (str(v).strip() if v is not None else "") for k, v in raw_row.items() if k is not None}
                sym = row.get("Symbol", "").upper()
                action = row.get("Action", "").upper()

                if not sym:
                    warnings.append(f"Row {line_num}: Missing Symbol; skipping row.")
                    continue
                if action not in ALLOWED_ACTIONS:
                    warnings.append(f"Row {line_num} ({sym}): Invalid Action '{action}' (expected PENDING/TRADE/AVOID); skipping.")
                    continue

                try:
                    float(row["Short_Strike"])
                    float(row["Hedge_Strike"])
                except (KeyError, ValueError):
                    warnings.append(f"Row {line_num} ({sym}): Invalid numeric strike values; skipping.")
                    continue

                if action == "TRADE":
                    row["Symbol"] = sym
                    row["Action"] = "TRADE"
                    approved.append(row)

        return approved, warnings

    # --- 2. IDEMPOTENCY ORDER LEDGER OPERATIONS ---

    def get_recorded_idempotency_keys(self) -> set:
        self.ensure_files_exist()
        keys = set()
        with open(self.ledger_path, "r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                key = (row.get("Idempotency_Key") or "").strip()
                if key:
                    keys.add(key)
        return keys

    def append_ledger_entry(self, entry: Dict[str, str]) -> None:
        self.ensure_files_exist()
        with open(self.ledger_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=LEDGER_COLUMNS)
            writer.writerow({col: entry.get(col, "") for col in LEDGER_COLUMNS})

    # --- 3. TRADING JOURNAL OPERATIONS ---

    def load_journal_records(self) -> List[FillRecord]:
        self.ensure_files_exist()
        records: List[FillRecord] = []
        with open(self.journal_path, "r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if not row or not (row.get("Symbol") or "").strip():
                    continue
                records.append(
                    FillRecord(
                        entry_date=row["Entry_Date"].strip(),
                        symbol=row["Symbol"].strip().upper(),
                        sector=row["Sector"].strip().upper(),
                        tier=row["Tier"].strip(),
                        strategy=row["Strategy"].strip().upper(),
                        expiry=row["Expiry"].strip(),
                        t_minus_4_alert=row["T_Minus_4_Alert"].strip(),
                        lots=int(float(row["Lots"])),
                        qty=int(float(row["Qty"])),
                        short_strike=float(row["Short_Strike"]),
                        short_sec_id=row["Short_SecID"].strip(),
                        hedge_strike=float(row["Hedge_Strike"]),
                        hedge_sec_id=row["Hedge_SecID"].strip(),
                        actual_short_fill=float(row["Actual_Short_Fill"]),
                        actual_hedge_fill=float(row["Actual_Hedge_Fill"]),
                        actual_net_credit=float(row["Actual_Net_Credit"]),
                        actual_yield_pct=float(row["Actual_Yield_%"]),
                        actual_max_risk_inr=float(row["Actual_Max_Risk_INR"]),
                        target_75pct_exit_debit=float(row["Target_75Pct_Exit_Debit"]),
                        conviction_1_to_5=row.get("Conviction_1_to_5", "").strip(),
                        status=row.get("Status", "OPEN").strip().upper(),
                        exit_date=row.get("Exit_Date", "").strip(),
                        exit_debit=row.get("Exit_Debit", "").strip(),
                        net_pnl_inr=row.get("Net_PnL_INR", "").strip(),
                        exit_reason=row.get("Exit_Reason", "").strip(),
                    )
                )
        return records

    def save_journal_records(self, records: List[FillRecord]) -> None:
        self.ensure_files_exist()
        with open(self.journal_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=JOURNAL_COLUMNS)
            writer.writeheader()
            for rec in records:
                d = asdict(rec)
                writer.writerow({
                    "Entry_Date": d["entry_date"],
                    "Symbol": d["symbol"],
                    "Sector": d["sector"],
                    "Tier": d["tier"],
                    "Strategy": d["strategy"],
                    "Expiry": d["expiry"],
                    "T_Minus_4_Alert": d["t_minus_4_alert"],
                    "Lots": d["lots"],
                    "Qty": d["qty"],
                    "Short_Strike": d["short_strike"],
                    "Short_SecID": d["short_sec_id"],
                    "Hedge_Strike": d["hedge_strike"],
                    "Hedge_SecID": d["hedge_sec_id"],
                    "Actual_Short_Fill": d["actual_short_fill"],
                    "Actual_Hedge_Fill": d["actual_hedge_fill"],
                    "Actual_Net_Credit": d["actual_net_credit"],
                    "Actual_Yield_%": d["actual_yield_pct"],
                    "Actual_Max_Risk_INR": d["actual_max_risk_inr"],
                    "Target_75Pct_Exit_Debit": d["target_75pct_exit_debit"],
                    "Conviction_1_to_5": d["conviction_1_to_5"],
                    "Status": d["status"],
                    "Exit_Date": d["exit_date"],
                    "Exit_Debit": d["exit_debit"],
                    "Net_PnL_INR": d["net_pnl_inr"],
                    "Exit_Reason": d["exit_reason"],
                })

    # --- 4. APPEND-ONLY TELEMETRY LOG OPERATIONS ---

    def append_telemetry_run(self, record: TelemetryRunRecord) -> None:
        self.ensure_files_exist()
        row = asdict(record)
        with open(self.telemetry_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=TELEMETRY_COLUMNS)
            writer.writerow({col: row.get(col, "") for col in TELEMETRY_COLUMNS})
