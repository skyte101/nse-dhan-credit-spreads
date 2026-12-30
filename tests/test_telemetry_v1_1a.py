import csv
import datetime
from pathlib import Path
from unittest.mock import MagicMock
import numpy as np
import pandas as pd
import pytz
from adapters.storage_csv import TELEMETRY_COLUMNS, CsvStorageAdapter
from core.models import CandidateSetup
from core.telemetry import (
    REJECTION_BREACH_FILTER,
    REJECTION_EARNINGS_10D,
    REJECTION_EMA_TREND,
    REJECTION_LIQUIDITY,
    TelemetryRunRecord,
    diagnose_daily_dataframe,
)
from runners.run_eod_scan import run_eod_scan
from runners.run_morning_execute import run_morning_execute


def _make_flat_liquid_df(rows: int = 90, close_px: float = 1000.0) -> pd.DataFrame:
    dates = pd.date_range("2026-08-01", periods=rows, freq="B")
    return pd.DataFrame({
        "DateStr": [d.strftime("%Y-%m-%d") for d in dates],
        "Open": np.full(rows, close_px),
        "High": np.full(rows, close_px * 1.005),
        "Low": np.full(rows, close_px * 0.995),
        "Close": np.full(rows, close_px),
        "Volume": np.full(rows, 1_000_000.0),
    })


def test_diagnose_daily_dataframe_classifies_liquidity_and_ema_trend():
    # Low liquidity / short dataframe -> DROP_LIQUIDITY
    short_df = _make_flat_liquid_df(rows=40, close_px=500.0)
    setup_low, reason_low = diagnose_daily_dataframe("TEST", "IT", short_df, india_vix=14.0)
    assert setup_low is None
    assert reason_low == REJECTION_LIQUIDITY

    # Liquid flat dataframe with no 25/45 EMA crossover -> DROP_EMA_TREND
    flat_df = _make_flat_liquid_df(rows=90, close_px=1000.0)
    setup_flat, reason_flat = diagnose_daily_dataframe("TEST", "IT", flat_df, india_vix=14.0)
    assert setup_flat is None
    assert reason_flat == REJECTION_EMA_TREND


def test_storage_append_telemetry_run_creates_headers_and_appends_rows(tmp_path: Path):
    telemetry_file = tmp_path / "telemetry_runs.csv"
    store = CsvStorageAdapter(
        queue_path=str(tmp_path / "queue.csv"),
        ledger_path=str(tmp_path / "ledger.csv"),
        journal_path=str(tmp_path / "journal.csv"),
        telemetry_path=str(telemetry_file),
    )

    store.append_telemetry_run(
        TelemetryRunRecord(
            run_date_ist="2026-12-30",
            workflow_name="eod_scan",
            trigger_delay_sec=12,
            runtime_sec=4.5,
            universe_total=180,
            universe_fetched_pct=98.5,
            drop_ema_trend=150,
            drop_swing_pivot=20,
            drop_breach_filter=6,
            drop_earnings_10d=2,
            candidates_output=2,
        )
    )
    store.append_telemetry_run(
        TelemetryRunRecord(
            run_date_ist="2026-12-31",
            workflow_name="morning_execute",
            morning_approved_count=2,
            drop_oi_lt_500=1,
            orders_executed=1,
        )
    )

    with open(telemetry_file, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 2
    assert list(rows[0].keys()) == TELEMETRY_COLUMNS
    assert rows[0]["workflow_name"] == "eod_scan"
    assert rows[0]["drop_ema_trend"] == "150"
    assert rows[0]["candidates_output"] == "2"
    assert rows[1]["workflow_name"] == "morning_execute"
    assert rows[1]["drop_oi_lt_500"] == "1"
    assert rows[1]["orders_executed"] == "1"


def test_eod_and_morning_runners_smoke_emit_telemetry_rows(tmp_path: Path):
    ist = pytz.timezone("Asia/Kolkata")
    telemetry_file = tmp_path / "telemetry_runs.csv"
    store = CsvStorageAdapter(
        queue_path=str(tmp_path / "queue.csv"),
        ledger_path=str(tmp_path / "ledger.csv"),
        journal_path=str(tmp_path / "journal.csv"),
        telemetry_path=str(telemetry_file),
    )
    notifier = MagicMock()

    # Smoke 1: EOD scan with 1 liquid symbol failing EMA trend logs 1 eod_scan telemetry row
    market = MagicMock()
    market.discover_active_fno_symbols.return_value = ["INFY"]
    market.fetch_india_vix.return_value = 14.0
    market.fetch_daily_candles_batch.return_value = ({"INFY": _make_flat_liquid_df()}, 100.0)

    eod_time = ist.localize(datetime.datetime(2026, 12, 30, 15, 50, 15))
    run_eod_scan(
        market=market,
        storage=store,
        notifier=notifier,
        now_ist=eod_time,
        state_path=tmp_path / "eod_last_run.txt",
    )

    # Smoke 2: Morning execute with 0 TRADE rows logs 1 morning_execute telemetry row
    broker = MagicMock(dry_run=True)
    morning_time = ist.localize(datetime.datetime(2026, 12, 31, 9, 25, 10))
    run_morning_execute(
        broker=broker,
        storage=store,
        notifier=notifier,
        now_ist=morning_time,
    )

    with open(telemetry_file, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) == 2
    assert rows[0]["workflow_name"] == "eod_scan"
    assert rows[0]["trigger_delay_sec"] == "15"
    assert rows[0]["drop_ema_trend"] == "1"
    assert rows[1]["workflow_name"] == "morning_execute"
    assert rows[1]["trigger_delay_sec"] == "10"
    assert rows[1]["morning_approved_count"] == "0"