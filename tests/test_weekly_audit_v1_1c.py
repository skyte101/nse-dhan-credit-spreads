import datetime
from pathlib import Path
from unittest.mock import MagicMock
import pandas as pd
import pytz
from adapters.storage_csv import CsvStorageAdapter
from core.models import FillRecord
from core.telemetry import (
    ShadowOutcomeRecord,
    TelemetryRunRecord,
    compute_weekly_audit_summary,
    render_weekly_markdown_report,
    render_weekly_ntfy_bullets,
)
from runners.run_weekly_audit import run_weekly_audit


def test_weekly_audit_summary_handles_empty_data_without_division_by_zero():
    summary = compute_weekly_audit_summary(
        telemetry_runs=[],
        shadow_records=[],
        journal_records=[],
        as_of_date_str="2027-01-02",
        lookback_days=7,
    )
    assert summary.weekly_eod_runs == 0
    assert summary.weekly_morning_runs == 0
    assert summary.top_bottleneck_name == "NONE"
    assert summary.raw_shadow_win_rate_pct is None
    assert summary.journal_realized_win_rate_pct is None

    md = render_weekly_markdown_report(summary)
    bullets = render_weekly_ntfy_bullets(summary)
    assert "N/A (0 closed)" in md
    assert len(bullets.splitlines()) == 5


def test_weekly_audit_summary_computes_bottleneck_and_counterfactual_alpha():
    runs = [
        TelemetryRunRecord(
            run_date_ist="2026-12-30",
            workflow_name="eod_scan",
            trigger_delay_sec=14,
            universe_total=180,
            universe_fetched_pct=98.0,
            drop_ema_trend=145,
            drop_swing_pivot=25,
            candidates_output=3,
        ),
        TelemetryRunRecord(
            run_date_ist="2026-12-31",
            workflow_name="morning_execute",
            trigger_delay_sec=20,
            morning_approved_count=2,
            drop_oi_lt_500=1,
            orders_executed=1,
        ),
    ]

    shadows = [
        # 1. Human TRADE -> EXECUTED -> SHADOW_WIN
        ShadowOutcomeRecord(
            shadow_id="2026-11-20_INFY_BEAR_CALL_SPREAD_1600.00",
            scan_date="2026-11-20",
            symbol="INFY",
            sector="IT",
            strategy="BEAR_CALL_SPREAD",
            setup_tier="TIER_A_MACRO_SWING",
            spot_close=1500.0,
            short_strike=1600.0,
            hedge_strike=1680.0,
            est_net_credit=12.0,
            est_yield_pct=15.0,
            target_expiry="2026-12-31",
            operator_action="TRADE",
            morning_gate_result="EXECUTED",
            status="CLOSED",
            shadow_outcome="SHADOW_WIN",
        ),
        # 2. Human AVOID -> HUMAN_AVOID -> SHADOW_LOSS (good human skip!)
        ShadowOutcomeRecord(
            shadow_id="2026-11-20_TCS_BEAR_CALL_SPREAD_4000.00",
            scan_date="2026-11-20",
            symbol="TCS",
            sector="IT",
            strategy="BEAR_CALL_SPREAD",
            setup_tier="TIER_B_POST_PIVOT",
            spot_close=3850.0,
            short_strike=4000.0,
            hedge_strike=4200.0,
            est_net_credit=25.0,
            est_yield_pct=12.5,
            target_expiry="2026-12-31",
            operator_action="AVOID",
            morning_gate_result="HUMAN_AVOID",
            status="CLOSED",
            shadow_outcome="SHADOW_LOSS",
        ),
        # 3. Chain-rejected SKIP_OI_LT_500 -> SHADOW_WIN
        ShadowOutcomeRecord(
            shadow_id="2026-11-20_WIPRO_BEAR_CALL_SPREAD_320.00",
            scan_date="2026-11-20",
            symbol="WIPRO",
            sector="IT",
            strategy="BEAR_CALL_SPREAD",
            setup_tier="TIER_B_POST_PIVOT",
            spot_close=300.0,
            short_strike=320.0,
            hedge_strike=340.0,
            est_net_credit=3.0,
            est_yield_pct=15.0,
            target_expiry="2026-12-31",
            operator_action="TRADE",
            morning_gate_result="SKIP_OI_LT_500",
            status="CLOSED",
            shadow_outcome="SHADOW_WIN",
        ),
    ]

    journal = [
        FillRecord(
            entry_date="2026-11-21",
            symbol="INFY",
            sector="IT",
            tier="TIER_A_MACRO_SWING",
            strategy="BEAR_CALL_SPREAD",
            expiry="2026-12-31",
            t_minus_4_alert="2026-12-27",
            lots=1,
            qty=400,
            short_strike=1600.0,
            short_sec_id="1001",
            hedge_strike=1680.0,
            hedge_sec_id="1002",
            actual_short_fill=15.0,
            actual_hedge_fill=3.0,
            actual_net_credit=12.0,
            actual_yield_pct=15.0,
            actual_max_risk_inr=27200.0,
            target_75pct_exit_debit=3.0,
            status="CLOSED",
            exit_date="2026-12-15",
            exit_debit="2.5",
            net_pnl_inr="3800.0",
            exit_reason="TARGET_75PCT",
        )
    ]

    summary = compute_weekly_audit_summary(
        telemetry_runs=runs,
        shadow_records=shadows,
        journal_records=journal,
        as_of_date_str="2027-01-02",
        lookback_days=7,
    )

    assert summary.top_bottleneck_name == "DROP_EMA_TREND"
    assert summary.top_bottleneck_count == 145
    assert summary.raw_shadow_win_rate_pct == 66.7  # 2 of 3 closed shadow setups won
    assert summary.human_trade_shadow_win_rate_pct == 100.0  # 2 of 2 TRADE rows won
    assert summary.human_avoid_shadow_win_rate_pct == 0.0  # 0 of 1 AVOID row won
    assert summary.chain_rejected_shadow_win_rate_pct == 100.0  # 1 of 1 SKIP_OI won
    assert summary.journal_realized_win_rate_pct == 100.0
    assert summary.journal_cumulative_pnl_inr == 3800.0
    assert summary.graduation_sla_ok is True


def test_run_weekly_audit_smoke_grades_expired_shadows_writes_report_and_notifies(tmp_path: Path):
    ist = pytz.timezone("Asia/Kolkata")
    store = CsvStorageAdapter(
        queue_path=str(tmp_path / "queue.csv"),
        ledger_path=str(tmp_path / "ledger.csv"),
        journal_path=str(tmp_path / "journal.csv"),
        telemetry_path=str(tmp_path / "telemetry.csv"),
        shadow_path=str(tmp_path / "shadow.csv"),
    )

    # Seed one OPEN shadow setup whose target_expiry (2026-12-31) has passed by Sat 2027-01-02
    open_rec = ShadowOutcomeRecord(
        shadow_id="2026-11-25_RELIANCE_BEAR_CALL_SPREAD_1400.00",
        scan_date="2026-11-25",
        symbol="RELIANCE",
        sector="ENERGY",
        strategy="BEAR_CALL_SPREAD",
        setup_tier="TIER_A_MACRO_SWING",
        spot_close=1300.0,
        short_strike=1400.0,
        hedge_strike=1470.0,
        est_net_credit=10.0,
        est_yield_pct=14.29,
        target_expiry="2026-12-31",
        operator_action="AVOID",
        morning_gate_result="HUMAN_AVOID",
    )
    store.append_shadow_outcomes([open_rec])

    market = MagicMock()
    market.fetch_symbol_daily_history.return_value = pd.DataFrame({
        "DateStr": ["2026-12-10", "2026-12-31"],
        "Open": [1320.0, 1340.0],
        "High": [1350.0, 1360.0],
        "Low": [1310.0, 1330.0],
        "Close": [1340.0, 1355.0],
    })
    notifier = MagicMock()

    sat_ist = ist.localize(datetime.datetime(2027, 1, 2, 10, 0, 5))
    reports_dir = tmp_path / "reports"
    summary = run_weekly_audit(
        market=market,
        storage=store,
        notifier=notifier,
        now_ist=sat_ist,
        reports_dir=reports_dir,
    )

    # Verify shadow outcome was graded to CLOSED / SHADOW_WIN
    updated_shadows = store.load_shadow_outcomes()
    assert len(updated_shadows) == 1
    assert updated_shadows[0].status == "CLOSED"
    assert updated_shadows[0].shadow_outcome == "SHADOW_WIN"
    assert summary.raw_shadow_win_rate_pct == 100.0

    # Verify Markdown report & 5-bullet ntfy notification
    report_file = reports_dir / "weekly_2027-01-02.md"
    assert report_file.exists()
    content = report_file.read_text(encoding="utf-8")
    assert "Weekly System & Alpha Audit (2027-01-02)" in content
    notifier.send.assert_called_once()