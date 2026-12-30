import datetime
from unittest.mock import MagicMock
import pytz
from adapters.storage_csv import CsvStorageAdapter
from core.models import OptionLegQuote
from runners.run_eod_scan import run_eod_scan
from runners.run_intraday_monitor import run_intraday_monitor
from runners.run_morning_execute import run_morning_execute
from tests.test_core_domain import _build_synthetic_bear_reversal_df


def test_full_eod_to_morning_to_intraday_reconciliation_replay(tmp_path):
    ist = pytz.timezone("Asia/Kolkata")
    store = CsvStorageAdapter(
        queue_path=str(tmp_path / "daily_review_queue.csv"),
        ledger_path=str(tmp_path / "order_ledger.csv"),
        journal_path=str(tmp_path / "trading_journal_credit_spreads.csv"),
    )

    notifier = MagicMock()
    notifier.send.return_value = True

    # --- STAGE 1: 3:50 PM EOD SCAN ---
    df_liquid = _build_synthetic_bear_reversal_df(avg_volume=1_500_000.0)
    market = MagicMock()
    market.discover_active_fno_symbols.return_value = ["RELIANCE"]
    market.fetch_india_vix.return_value = 14.5
    market.fetch_daily_candles_batch.return_value = ({"RELIANCE": df_liquid}, 100.0)
    market.has_earnings_within_days.return_value = False
    market.resolve_sector.return_value = "ENERGY"

    eod_ist = ist.localize(datetime.datetime(2026, 12, 30, 15, 50, 0))
    candidates = run_eod_scan(
        market=market,
        storage=store,
        notifier=notifier,
        now_ist=eod_ist,
        state_path=tmp_path / "eod_last_run.txt",
    )
    assert len(candidates) == 1
    assert candidates[0].symbol == "RELIANCE"
    assert notifier.send.called

    # --- STAGE 2: USER EDITS CSV ON GITHUB (PENDING -> TRADE) ---
    raw_csv = (tmp_path / "daily_review_queue.csv").read_text(encoding="utf-8")
    (tmp_path / "daily_review_queue.csv").write_text(
        raw_csv.replace(",PENDING,", ",TRADE,"),
        encoding="utf-8",
    )

    # --- STAGE 3: 9:25 AM MORNING EXECUTION ---
    short_target = candidates[0].short_strike
    hedge_target = candidates[0].hedge_strike
    snapped_short = round(short_target + 5.0, 2)
    snapped_hedge = round(hedge_target + 5.0, 2)

    broker = MagicMock()
    broker.dry_run = False
    broker.get_underlying_and_lot_info.return_value = (2885, 250)
    broker.select_target_expiry.return_value = ("2027-01-28", 33)
    broker.fetch_option_chain_quotes.return_value = [
        OptionLegQuote(strike=snapped_short, security_id="9001", bid=23.5, ask=24.5, oi=3200),  # mid = 24.0
        OptionLegQuote(strike=snapped_hedge, security_id="9002", bid=8.8, ask=9.2, oi=2100),    # mid = 9.0 -> cr = 15.0
    ]
    broker.execute_hedge_first_spread.return_value = {
        "hedge_status": "TRADED",
        "short_status": "TRADED",
        "hedge_fill_px": 9.0,
        "short_fill_px": 24.0,
        "orphan_warning": False,
        "raw": {},
    }

    morning_dt = ist.localize(datetime.datetime(2026, 12, 26, 9, 25))
    filled = run_morning_execute(
        broker=broker,
        storage=store,
        notifier=notifier,
        now_ist=morning_dt,
        enforce_cutoff=True,
    )
    assert len(filled) == 1
    assert "RELIANCE" in filled[0]

    # Verify queue was cleared, ledger recorded, and journal has 1 OPEN trade
    approved_after, _ = store.read_approved_queue_rows()
    assert approved_after == []
    assert len(store.get_recorded_idempotency_keys()) == 1
    journal = store.load_journal_records()
    assert len(journal) == 1
    assert journal[0].status == "OPEN"
    assert journal[0].actual_net_credit == 15.0

    # --- STAGE 4A: 12:30 PM INTRADAY MONITOR (75% PROFIT TARGET HIT) ---
    # Entry credit = 15.0, 75% exit target debit = 3.75. MTM = +₹3,000 -> buyback debit = 15 - (3000/250) = 3.0 <= 3.75
    broker.get_positions_by_security_id.return_value = {
        "9001": {"netQty": -250, "unrealizedProfit": 3750.0},
        "9002": {"netQty": 250, "unrealizedProfit": -750.0},
    }
    broker.get_today_exit_fills_by_security_id.return_value = {}

    alerts_open = run_intraday_monitor(
        broker=broker,
        storage=store,
        notifier=notifier,
        now_ist=ist.localize(datetime.datetime(2027, 1, 8, 12, 30)),
    )
    assert any(a.alert_type == "PROFIT_75_PCT" for a in alerts_open)
    assert store.load_journal_records()[0].status == "OPEN"

    # --- STAGE 4B: 3:05 PM INTRADAY MONITOR (USER CLOSED BOTH LEGS -> AUTO-RECONCILED) ---
    broker.get_positions_by_security_id.return_value = {
        "9001": {"netQty": 0, "realizedProfit": 4000.0},
        "9002": {"netQty": 0, "realizedProfit": -1000.0},
    }
    alerts_closed = run_intraday_monitor(
        broker=broker,
        storage=store,
        notifier=notifier,
        now_ist=ist.localize(datetime.datetime(2027, 1, 8, 15, 5)),
    )
    assert any(a.alert_type == "AUTO_RECONCILED_CLOSE" for a in alerts_closed)
    final_rec = store.load_journal_records()[0]
    assert final_rec.status == "CLOSED"
    assert float(final_rec.net_pnl_inr) == 3000.0


def test_morning_executor_aborts_after_1045_ist_cutoff(tmp_path):
    ist = pytz.timezone("Asia/Kolkata")
    store = CsvStorageAdapter(
        queue_path=str(tmp_path / "q.csv"),
        ledger_path=str(tmp_path / "l.csv"),
        journal_path=str(tmp_path / "j.csv"),
    )
    notifier = MagicMock()
    broker = MagicMock()

    late_dt = ist.localize(datetime.datetime(2026, 12, 26, 11, 5))
    res = run_morning_execute(
        broker=broker,
        storage=store,
        notifier=notifier,
        now_ist=late_dt,
        enforce_cutoff=True,
    )
    assert res == []
    broker.connect.assert_not_called()
