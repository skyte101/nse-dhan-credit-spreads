import datetime
from pathlib import Path
import time
import pytz
from adapters.market_data_yf import MarketDataAdapter
from adapters.notifier_ntfy import NtfyNotifier
from adapters.storage_csv import CsvStorageAdapter
from config import get_github_repo_review_url
from core.models import CandidateSetup
from core.telemetry import (
    REJECTION_BREACH_FILTER,
    REJECTION_EARNINGS_10D,
    REJECTION_EMA_TREND,
    REJECTION_SWING_PIVOT,
    TelemetryRunRecord,
    build_shadow_record_from_setup,
    diagnose_daily_dataframe,
)


def run_eod_scan(
    market: MarketDataAdapter | None = None,
    storage: CsvStorageAdapter | None = None,
    notifier: NtfyNotifier | None = None,
    now_ist: datetime.datetime | None = None,
    state_path: Path | str = Path("data/eod_last_run.txt"),
) -> list[CandidateSetup]:
    start_monotonic = time.monotonic()
    market = market or MarketDataAdapter()
    storage = storage or CsvStorageAdapter()
    notifier = notifier or NtfyNotifier()

    ist = pytz.timezone("Asia/Kolkata")
    current_ist = now_ist if now_ist is not None else datetime.datetime.now(ist)
    today_str = current_ist.strftime("%Y-%m-%d")
    state_file = Path(state_path)

    print(f"=== EOD Credit Spread Scan Started ({current_ist.strftime('%Y-%m-%d %H:%M IST')}) ===")

    # 0a. Market-close time guard: NSE closes at 15:30 IST; never run EOD scan during pre-market or live hours
    market_close_ist = current_ist.replace(hour=15, minute=30, second=0, microsecond=0)
    if current_ist < market_close_ist:
        print(
            f"[TIME GUARD SKIP] Current IST time ({current_ist.strftime('%H:%M')}) is before "
            f"15:30 IST market close. Aborting EOD scan to protect review queue."
        )
        return []

    # 0b. Same-day idempotency guard: prevent delayed crons from overwriting reviewed queues or double-alerting
    if state_file.exists():
        last_run_date = state_file.read_text(encoding="utf-8").strip()
        if last_run_date == today_str:
            print(f"[IDEMPOTENT SKIP] EOD scan already completed for {today_str}. Skipping duplicate run.")
            return []

    # 1. Discover all active NSE F&O stocks dynamically
    symbols = market.discover_active_fno_symbols(force_refresh=True)
    print(f"Discovered {len(symbols)} active NSE F&O symbols.")

    # 2. Fetch India VIX & batch Daily OHLCV with >= 80% dead-man switch
    india_vix = market.fetch_india_vix()
    print(f"Settled India VIX: {india_vix}")

    try:
        candles_map, health_pct = market.fetch_daily_candles_batch(symbols)
        print(f"Universe data health: {len(candles_map)}/{len(symbols)} ({health_pct}%)")
    except RuntimeError as err:
        notifier.send(
            title="CRITICAL: EOD Scan Aborted (Data Health Failure)",
            message=str(err),
            priority=5,
            tags="rotating_light",
            now_ist=current_ist,
        )
        raise

    # 3. Run pure domain scanner + funnel telemetry classification across every symbol
    shortlisted: list[CandidateSetup] = []
    drop_ema_trend = 0
    drop_swing_pivot = 0
    drop_breach_filter = 0
    drop_earnings_10d = 0

    for sym in symbols:
        df = candles_map.get(sym)
        if df is None:
            continue

        prelim, reject_reason = diagnose_daily_dataframe(
            symbol=sym,
            sector="PENDING",
            df=df,
            india_vix=india_vix,
            has_upcoming_earnings=False,
        )
        if prelim is None:
            if reject_reason == REJECTION_EMA_TREND:
                drop_ema_trend += 1
            elif reject_reason == REJECTION_SWING_PIVOT:
                drop_swing_pivot += 1
            elif reject_reason == REJECTION_BREACH_FILTER:
                drop_breach_filter += 1
            continue

        if market.has_earnings_within_days(sym, days=10):
            print(f"[SKIP EARNINGS] {sym}: Upcoming earnings within 10 days.")
            drop_earnings_10d += 1
            continue

        sector = market.resolve_sector(sym)
        final_setup, _ = diagnose_daily_dataframe(
            symbol=sym,
            sector=sector,
            df=df,
            india_vix=india_vix,
            has_upcoming_earnings=False,
        )
        if final_setup is not None:
            shortlisted.append(final_setup)

    # Sort Tier C (Macro Extreme) first, then highest estimated yield %
    shortlisted.sort(key=lambda c: (0 if c.setup_tier == "TIER_C_MACRO_EXTREME" else 1, -c.est_yield_pct))

    # 4. Write review queue CSV, append shadow outcomes, record scan date, append telemetry & notify
    storage.write_review_queue(shortlisted)
    if shortlisted:
        shadow_records = [build_shadow_record_from_setup(c) for c in shortlisted]
        storage.append_shadow_outcomes(shadow_records)

    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(today_str, encoding="utf-8")

    scheduled_ist = current_ist.replace(hour=15, minute=50, second=0, microsecond=0)
    trigger_delay_sec = max(0, int((current_ist - scheduled_ist).total_seconds()))
    runtime_sec = round(time.monotonic() - start_monotonic, 2)

    storage.append_telemetry_run(
        TelemetryRunRecord(
            run_date_ist=today_str,
            workflow_name="eod_scan",
            trigger_delay_sec=trigger_delay_sec,
            runtime_sec=runtime_sec,
            universe_total=len(symbols),
            universe_fetched_pct=float(health_pct),
            drop_ema_trend=drop_ema_trend,
            drop_swing_pivot=drop_swing_pivot,
            drop_breach_filter=drop_breach_filter,
            drop_earnings_10d=drop_earnings_10d,
            drop_sector_cap=0,
            candidates_output=len(shortlisted),
        )
    )

    review_url = get_github_repo_review_url()

    if shortlisted:
        lines = [
            f"India VIX: {india_vix} | Setups Found: {len(shortlisted)}",
            "Edit Action -> TRADE or AVOID before 9:00 AM IST:",
        ]
        for c in shortlisted:
            lines.append(
                f"• {c.symbol} ({c.strategy[:9]} | {c.setup_tier[:6]}): "
                f"{c.short_strike}/{c.hedge_strike} | Est ₹{c.est_net_credit} ({c.est_yield_pct}%)"
            )
        notifier.send(
            title=f"EOD Scan: {len(shortlisted)} Credit Spread Setups Ready",
            message="\n".join(lines),
            priority=4,
            click_url=review_url,
            tags="clipboard,chart_with_upwards_trend",
            now_ist=current_ist,
        )
    else:
        notifier.send(
            title="EOD Scan Complete: 0 Setups Today",
            message=f"Scanned {len(candles_map)} liquid NSE F&O stocks (VIX {india_vix}). No A+ setups matched all 5 gates.",
            priority=2,
            tags="white_check_mark",
            now_ist=current_ist,
        )

    print(f"=== EOD Scan Complete: {len(shortlisted)} candidates saved to {storage.queue_path} ===")
    return shortlisted


if __name__ == "__main__":
    run_eod_scan()
