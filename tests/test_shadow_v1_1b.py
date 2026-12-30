import datetime
from pathlib import Path
from unittest.mock import MagicMock
import numpy as np
import pandas as pd
import pytz
from adapters.storage_csv import CsvStorageAdapter
from core.models import CandidateSetup
from core.telemetry import (
    ShadowOutcomeRecord,
    build_shadow_id,
    build_shadow_record_from_setup,
    estimate_target_nse_expiry,
    grade_shadow_outcome,
)
from runners.run_eod_scan import run_eod_scan
from runners.run_morning_execute import run_morning_execute


def test_estimate_target_nse_expiry_returns_last_thursday():
    # 2026-12-30 + 35 days -> 2027-02-03 -> last Thursday of Feb 2027 is 2027-02-25
    expiry = estimate_target_nse_expiry("2026-12-30", target_dte=35)
    assert expiry == "2027-02-25"
    dt = datetime.date.fromisoformat(expiry)
    assert dt.weekday() == 3  # Thursday


def test_grade_shadow_outcome_call_and_put_win_loss_and_open():
    # 1. Before target_expiry -> stays OPEN
    rec_open = ShadowOutcomeRecord(
        shadow_id="2026-12-30_INFY_BEAR_CALL_SPREAD_1600.00",
        scan_date="2026-12-30",
        symbol="INFY",
        sector="IT",
        strategy="BEAR_CALL_SPREAD",
        setup_tier="TIER_A_MACRO_SWING",
        spot_close=1500.0,
        short_strike=1600.0,
        hedge_strike=1680.0,
        est_net_credit=12.0,
        est_yield_pct=15.0,
        target_expiry="2027-02-25",
    )
    window_df = pd.DataFrame({
        "DateStr": ["2027-01-15", "2027-02-25"],
        "Close": [1580.0, 1590.0],
    })
    still_open = grade_shadow_outcome(rec_open, window_df, as_of_date_str="2027-02-20")
    assert still_open.status == "OPEN"
    assert still_open.shadow_outcome == "OPEN"

    # 2. At/after target_expiry with max close 1590 < 1600 short call -> SHADOW_WIN
    graded_win = grade_shadow_outcome(rec_open, window_df, as_of_date_str="2027-02-25")
    assert graded_win.status == "CLOSED"
    assert graded_win.shadow_outcome == "SHADOW_WIN"
    assert graded_win.extreme_underlying_px == "1590.00"
    assert graded_win.final_close_px == "1590.00"

    # 3. Bear Call breached (close 1605 >= 1600) -> SHADOW_LOSS
    rec_call_loss = ShadowOutcomeRecord(
        shadow_id="2026-12-30_TCS_BEAR_CALL_SPREAD_1600.00",
        scan_date="2026-12-30",
        symbol="TCS",
        sector="IT",
        strategy="BEAR_CALL_SPREAD",
        setup_tier="TIER_A_MACRO_SWING",
        spot_close=1500.0,
        short_strike=1600.0,
        hedge_strike=1680.0,
        est_net_credit=12.0,
        est_yield_pct=15.0,
        target_expiry="2027-02-25",
    )
    breach_call_df = pd.DataFrame({
        "DateStr": ["2027-01-20", "2027-02-25"],
        "Close": [1605.0, 1550.0],
    })
    graded_call_loss = grade_shadow_outcome(rec_call_loss, breach_call_df, as_of_date_str="2027-02-26")
    assert graded_call_loss.shadow_outcome == "SHADOW_LOSS"
    assert graded_call_loss.extreme_underlying_px == "1605.00"

    # 4. Bull Put breached (min close 945 <= 950 short put) -> SHADOW_LOSS
    rec_put_loss = ShadowOutcomeRecord(
        shadow_id="2026-12-30_HDFCBANK_BULL_PUT_SPREAD_950.00",
        scan_date="2026-12-30",
        symbol="HDFCBANK",
        sector="BANKING",
        strategy="BULL_PUT_SPREAD",
        setup_tier="TIER_B_POST_PIVOT",
        spot_close=1000.0,
        short_strike=950.0,
        hedge_strike=900.0,
        est_net_credit=8.0,
        est_yield_pct=16.0,
        target_expiry="2027-02-25",
    )
    breach_put_df = pd.DataFrame({
        "DateStr": ["2027-02-10", "2027-02-25"],
        "Close": [945.0, 980.0],
    })
    graded_put_loss = grade_shadow_outcome(rec_put_loss, breach_put_df, as_of_date_str="2027-02-25")
    assert graded_put_loss.shadow_outcome == "SHADOW_LOSS"
    assert graded_put_loss.extreme_underlying_px == "945.00"


def test_storage_shadow_outcomes_deduplicates_and_updates_morning_decisions(tmp_path: Path):
    store = CsvStorageAdapter(
        queue_path=str(tmp_path / "queue.csv"),
        ledger_path=str(tmp_path / "ledger.csv"),
        journal_path=str(tmp_path / "journal.csv"),
        telemetry_path=str(tmp_path / "telemetry.csv"),
        shadow_path=str(tmp_path / "shadow.csv"),
    )

    setup = CandidateSetup(
        scan_date="2026-12-30",
        symbol="RELIANCE",
        sector="ENERGY",
        strategy="BEAR_CALL_SPREAD",
        setup_tier="TIER_A_MACRO_SWING",
        rejection="NONE",
        spot_close=1300.0,
        short_strike=1360.0,
        hedge_strike=1420.0,
        est_net_credit=9.0,
        est_yield_pct=15.0,
        avg_daily_turnover_cr=800.0,
    )
    rec = build_shadow_record_from_setup(setup)
    assert store.append_shadow_outcomes([rec]) == 1
    # Duplicate append must be ignored
    assert store.append_shadow_outcomes([rec]) == 0

    store.update_shadow_morning_decisions({
        rec.shadow_id: {
            "operator_action": "TRADE",
            "morning_gate_result": "EXECUTED",
            "target_expiry": "2027-01-28",
        }
    })

    loaded = store.load_shadow_outcomes()
    assert len(loaded) == 1
    assert loaded[0].operator_action == "TRADE"
    assert loaded[0].morning_gate_result == "EXECUTED"
    assert loaded[0].target_expiry == "2027-01-28"


def test_morning_runner_smoke_syncs_avoid_pending_and_trade_shadow_rows(tmp_path: Path):
    ist = pytz.timezone("Asia/Kolkata")
    store = CsvStorageAdapter(
        queue_path=str(tmp_path / "queue.csv"),
        ledger_path=str(tmp_path / "ledger.csv"),
        journal_path=str(tmp_path / "journal.csv"),
        telemetry_path=str(tmp_path / "telemetry.csv"),
        shadow_path=str(tmp_path / "shadow.csv"),
    )

    s_avoid = CandidateSetup(
        scan_date="2026-12-30",
        symbol="INFY",
        sector="IT",
        strategy="BEAR_CALL_SPREAD",
        setup_tier="TIER_A_MACRO_SWING",
        rejection="NONE",
        spot_close=1500.0,
        short_strike=1600.0,
        hedge_strike=1680.0,
        est_net_credit=12.0,
        est_yield_pct=15.0,
        avg_daily_turnover_cr=500.0,
        action="AVOID",
    )
    s_pending = CandidateSetup(
        scan_date="2026-12-30",
        symbol="WIPRO",
        sector="IT",
        strategy="BEAR_CALL_SPREAD",
        setup_tier="TIER_B_POST_PIVOT",
        rejection="NONE",
        spot_close=300.0,
        short_strike=320.0,
        hedge_strike=340.0,
        est_net_credit=3.0,
        est_yield_pct=15.0,
        avg_daily_turnover_cr=250.0,
        action="PENDING",
    )

    store.append_shadow_outcomes([
        build_shadow_record_from_setup(s_avoid),
        build_shadow_record_from_setup(s_pending),
    ])
    store.write_review_queue([s_avoid, s_pending])

    broker = MagicMock(dry_run=True)
    notifier = MagicMock()
    morning_time = ist.localize(datetime.datetime(2026, 12, 31, 9, 25, 0))
    run_morning_execute(broker=broker, storage=store, notifier=notifier, now_ist=morning_time)

    rows = {r.symbol: r for r in store.load_shadow_outcomes()}
    assert rows["INFY"].operator_action == "AVOID"
    assert rows["INFY"].morning_gate_result == "HUMAN_AVOID"
    assert rows["WIPRO"].operator_action == "EXPIRED_PENDING"
    assert rows["WIPRO"].morning_gate_result == "UNREVIEWED_PENDING"