import datetime
from pathlib import Path
from unittest.mock import MagicMock
import pytz
from runners.run_eod_scan import run_eod_scan


def test_run_eod_scan_blocks_before_market_close_1530_ist(tmp_path: Path):
    """Regression: EOD scan triggered at 09:25 IST must abort without overwriting queue or lockfile."""
    ist = pytz.timezone("Asia/Kolkata")
    morning_ist = ist.localize(datetime.datetime(2026, 12, 30, 9, 25, 0))

    state_file = tmp_path / "eod_last_run.txt"
    state_file.write_text("2026-12-29", encoding="utf-8")

    mock_market = MagicMock()
    mock_storage = MagicMock()
    mock_notifier = MagicMock()

    result = run_eod_scan(
        market=mock_market,
        storage=mock_storage,
        notifier=mock_notifier,
        now_ist=morning_ist,
        state_path=state_file,
    )

    assert result == []
    mock_market.discover_active_fno_symbols.assert_not_called()
    mock_storage.write_review_queue.assert_not_called()
    mock_notifier.send.assert_not_called()
    assert state_file.read_text(encoding="utf-8") == "2026-12-29"