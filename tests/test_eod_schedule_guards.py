import datetime
from unittest.mock import MagicMock, patch
import pytz

from adapters.notifier_ntfy import NtfyNotifier
from runners.run_eod_scan import run_eod_scan


def test_ntfy_caps_priority_during_ist_quiet_hours():
    """Between 22:00 and 07:00 IST, non-critical alerts (priority <= 4) must drop to priority 1 (silent)."""
    ist = pytz.timezone("Asia/Kolkata")
    late_night_ist = ist.localize(datetime.datetime(2026, 12, 29, 2, 20, 0))

    notifier = NtfyNotifier(topic="test-topic")
    with patch("adapters.notifier_ntfy.requests.post") as mock_post:
        mock_post.return_value.raise_for_status = MagicMock()
        notifier.send(
            title="EOD Scan: 2 Credit Spread Setups Ready",
            message="Test payload",
            priority=4,
            now_ist=late_night_ist,
        )

    assert mock_post.called
    sent_headers = mock_post.call_args.kwargs["headers"]
    assert sent_headers["Priority"] == "1", (
        f"Expected silent Priority '1' at 2:20 AM IST, got '{sent_headers['Priority']}'"
    )


def test_eod_scan_skips_duplicate_run_for_same_trading_day(tmp_path):
    """If an EOD scan already completed for today's IST date, a delayed cron must NOT overwrite the queue."""
    ist = pytz.timezone("Asia/Kolkata")
    scan_time = ist.localize(datetime.datetime(2026, 12, 29, 15, 50, 0))

    state_file = tmp_path / "eod_last_run.txt"
    state_file.write_text("2026-12-29", encoding="utf-8")

    mock_market = MagicMock()
    mock_storage = MagicMock()
    mock_notifier = MagicMock()

    result = run_eod_scan(
        market=mock_market,
        storage=mock_storage,
        notifier=mock_notifier,
        now_ist=scan_time,
        state_path=state_file,
    )

    assert result == []
    assert not mock_market.discover_active_fno_symbols.called, "Duplicate same-day EOD scan should skip market fetch"
    assert not mock_storage.write_review_queue.called, "Duplicate same-day EOD scan must not overwrite reviewed CSV"
    assert not mock_notifier.send.called, "Duplicate same-day EOD scan must not send duplicate ntfy alert"
