from unittest.mock import MagicMock, patch
import pandas as pd
import pytest
from adapters.broker_dhan import DhanBrokerAdapter
from adapters.market_data_yf import MarketDataAdapter
from adapters.notifier_ntfy import NtfyNotifier
from adapters.storage_csv import CsvStorageAdapter
from core.models import CandidateSetup, FillRecord, TradePlan


# --- 1. STORAGE CSV & PRE-MORTEM MITIGATION TESTS ---

def test_storage_sanitizes_mobile_csv_and_isolates_malformed_rows(tmp_path):
    q_path = tmp_path / "daily_review_queue.csv"
    l_path = tmp_path / "order_ledger.csv"
    j_path = tmp_path / "trading_journal_credit_spreads.csv"

    # Simulate messy mobile GitHub edit: leading/trailing spaces, lowercase 'trade', blank lines, bad action, extra comma
    q_path.write_text(
        "Scan_Date,Symbol,Sector,Strategy,Setup_Tier,Rejection,Spot_Close,Short_Strike,Hedge_Strike,Est_Net_Credit,Est_Yield_%,Avg_Turnover_Cr,Action,Conviction_1_to_5,Notes\n"
        "\n"
        "2026-12-25,  sbin ,BANKING,BEAR_CALL_SPREAD,TIER_B_POST_PIVOT,WICK_REJ,820.5,840.0,880.0,10.5,26.25,450.0, trade ,4, clean chart \n"
        "2026-12-25,INFY,IT,BULL_PUT_SPREAD,TIER_C_MACRO_EXTREME,ENGULF_CLOSE,1850.0,1800.0,1700.0,15.0,15.0,620.0,MAYBE,3,bad action token\n"
        "2026-12-25,TCS,IT,BEAR_CALL_SPREAD,TIER_B_POST_PIVOT,INSIDE_BAR,4100.0,4200.0,4400.0,22.0,11.0,510.0,TRADE,5,extra,comma\n"
        "2026-12-25,HDFCBANK,BANKING,BULL_PUT_SPREAD,TIER_C_MACRO_EXTREME,WICK_REJ,1720.0,1680.0,1600.0,12.0,15.0,890.0,AVOID,2,skip\n",
        encoding="utf-8",
    )

    store = CsvStorageAdapter(str(q_path), str(l_path), str(j_path))
    approved, warnings = store.read_approved_queue_rows()

    assert len(approved) == 1
    assert approved[0]["Symbol"] == "SBIN"
    assert approved[0]["Action"] == "TRADE"
    assert approved[0]["Notes"] == "clean chart"
    assert len(warnings) == 2  # INFY invalid action + TCS extra comma isolated without crashing SBIN


def test_idempotency_order_ledger_blocks_duplicate_keys(tmp_path):
    store = CsvStorageAdapter(
        str(tmp_path / "q.csv"),
        str(tmp_path / "ledger.csv"),
        str(tmp_path / "journal.csv"),
    )
    key = "2026-12-26|SBIN|BEAR_CALL_SPREAD|840.00|880.00"
    assert key not in store.get_recorded_idempotency_keys()

    store.append_ledger_entry({
        "Idempotency_Key": key,
        "Timestamp_IST": "2026-12-26 09:25:10",
        "Symbol": "SBIN",
        "Strategy": "BEAR_CALL_SPREAD",
        "Short_SecID": "5001",
        "Hedge_SecID": "5002",
        "Qty": "750",
        "Hedge_Order_Status": "TRADED",
        "Short_Order_Status": "TRADED",
        "Reconciled_To_Journal": "YES",
    })
    assert key in store.get_recorded_idempotency_keys()


def test_journal_roundtrip_persistence(tmp_path):
    store = CsvStorageAdapter(
        str(tmp_path / "q.csv"),
        str(tmp_path / "ledger.csv"),
        str(tmp_path / "journal.csv"),
    )
    rec = FillRecord(
        entry_date="2026-12-26",
        symbol="RELIANCE",
        sector="ENERGY",
        tier="TIER_C_MACRO_EXTREME",
        strategy="BEAR_CALL_SPREAD",
        expiry="2027-01-28",
        t_minus_4_alert="2027-01-24",
        lots=1,
        qty=250,
        short_strike=1320.0,
        short_sec_id="9001",
        hedge_strike=1380.0,
        hedge_sec_id="9002",
        actual_short_fill=24.0,
        actual_hedge_fill=9.0,
        actual_net_credit=15.0,
        actual_yield_pct=25.0,
        actual_max_risk_inr=11250.0,
        target_75pct_exit_debit=3.75,
        conviction_1_to_5="5",
    )
    store.save_journal_records([rec])
    loaded = store.load_journal_records()
    assert len(loaded) == 1
    assert loaded[0] == rec


# --- 2. MARKET DATA DEAD-MAN SWITCH & DYNAMIC UNIVERSE TESTS ---

def test_market_data_dead_man_switch_aborts_below_80_pct():
    adapter = MarketDataAdapter()
    # Mock yfinance download returning valid data for only 1 out of 5 symbols (20% < 80% threshold)
    dates = pd.bdate_range(end="2026-12-24", periods=90)
    valid_df = pd.DataFrame(
        {"Open": 100.0, "High": 105.0, "Low": 98.0, "Close": 102.0, "Volume": 1_000_000},
        index=dates,
    )
    empty_df = pd.DataFrame(
        {"Open": float("nan"), "High": float("nan"), "Low": float("nan"), "Close": float("nan"), "Volume": float("nan")},
        index=dates,
    )
    mock_multi = pd.concat(
        {
            "SBIN.NS": valid_df,
            "INFY.NS": empty_df,
            "TCS.NS": empty_df,
            "HDFCBANK.NS": empty_df,
            "RELIANCE.NS": empty_df,
        },
        axis=1,
    )

    with patch("adapters.market_data_yf.yf.download", return_value=mock_multi):
        with pytest.raises(RuntimeError, match="DEAD-MAN SWITCH TRIGGERED"):
            adapter.fetch_daily_candles_batch(["SBIN", "INFY", "TCS", "HDFCBANK", "RELIANCE"])


# --- 3. NTFY NOTIFIER & DHAN HEDGE-FIRST ORDER ORDERING TESTS ---

def test_ntfy_notifier_sanitizes_rupee_symbol_in_title():
    notifier = NtfyNotifier(topic="test-topic-123")
    with patch("adapters.notifier_ntfy.requests.post") as mock_post:
        mock_post.return_value.raise_for_status = MagicMock()
        ok = notifier.send(title="Fill Alert ₹15,000", message="Spread placed", priority=4)
        assert ok is True
        sent_headers = mock_post.call_args.kwargs["headers"]
        assert "₹" not in sent_headers["Title"]
        assert "INR 15,000" in sent_headers["Title"]
        assert sent_headers["Priority"] == "4"


def test_dhan_broker_places_buy_hedge_leg_before_sell_short_leg():
    broker = DhanBrokerAdapter(dry_run=False)
    mock_client = MagicMock()
    mock_client.NSE_FNO = "NSE_FNO"
    mock_client.BUY = "BUY"
    mock_client.SELL = "SELL"
    mock_client.LIMIT = "LIMIT"
    mock_client.MARGIN = "MARGIN"

    call_sequence = []

    def fake_place_order(**kwargs):
        call_sequence.append((kwargs["transaction_type"], kwargs["security_id"], kwargs["price"]))
        oid = "ORD_HEDGE_1" if kwargs["transaction_type"] == "BUY" else "ORD_SHORT_2"
        return {"data": {"orderId": oid}}

    mock_client.place_order.side_effect = fake_place_order
    mock_client.get_order_by_id.side_effect = lambda oid: {
        "data": {"orderStatus": "TRADED", "tradedPrice": 8.0 if oid == "ORD_HEDGE_1" else 20.0}
    }
    broker.dhan = mock_client

    plan = TradePlan(
        idempotency_key="2026-12-26|SBIN|BEAR_CALL_SPREAD|840.00|880.00",
        symbol="SBIN",
        sector="BANKING",
        strategy="BEAR_CALL_SPREAD",
        tier="TIER_B_POST_PIVOT",
        expiry="2027-01-28",
        dte=33,
        lot_size=750,
        lots=1,
        qty=750,
        short_strike=840.0,
        short_sec_id="5001",
        short_limit_px=20.0,
        hedge_strike=880.0,
        hedge_sec_id="5002",
        hedge_limit_px=8.0,
        expected_credit=12.0,
        expected_yield_pct=30.0,
        max_risk_inr=21000.0,
    )

    with patch("adapters.broker_dhan.time.sleep"):
        result = broker.execute_hedge_first_spread(plan)

    assert len(call_sequence) == 2
    assert call_sequence[0] == ("BUY", "5002", 8.0)    # Hedge leg MUST fire first
    assert call_sequence[1] == ("SELL", "5001", 20.0)  # Short leg fires second
    assert result["orphan_warning"] is False
    assert result["hedge_status"] == "TRADED"
    assert result["short_status"] == "TRADED"
