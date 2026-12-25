import datetime
import pytz
from adapters.market_data_yf import MarketDataAdapter
from adapters.notifier_ntfy import NtfyNotifier
from adapters.storage_csv import CsvStorageAdapter
from config import get_github_repo_review_url
from core.models import CandidateSetup
from core.strategy_scanner import evaluate_daily_dataframe


def run_eod_scan(
    market: MarketDataAdapter | None = None,
    storage: CsvStorageAdapter | None = None,
    notifier: NtfyNotifier | None = None,
) -> list[CandidateSetup]:
    market = market or MarketDataAdapter()
    storage = storage or CsvStorageAdapter()
    notifier = notifier or NtfyNotifier()

    ist = pytz.timezone("Asia/Kolkata")
    now_ist = datetime.datetime.now(ist)
    print(f"=== EOD Credit Spread Scan Started ({now_ist.strftime('%Y-%m-%d %H:%M IST')}) ===")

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
        )
        raise

    # 3. Run pure domain scanner across every symbol
    shortlisted: list[CandidateSetup] = []
    for sym in symbols:
        df = candles_map.get(sym)
        if df is None:
            continue

        # Fast initial technical + liquidity check before making per-ticker info/earnings calls
        prelim = evaluate_daily_dataframe(
            symbol=sym,
            sector="PENDING",
            df=df,
            india_vix=india_vix,
            has_upcoming_earnings=False,
        )
        if prelim is None:
            continue

        # Resolve sector & earnings only for candidates that passed all technical/liquidity gates
        if market.has_earnings_within_days(sym, days=10):
            print(f"[SKIP EARNINGS] {sym}: Upcoming earnings within 10 days.")
            continue

        sector = market.resolve_sector(sym)
        final_setup = evaluate_daily_dataframe(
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

    # 4. Write review queue CSV & notify via ntfy.sh
    storage.write_review_queue(shortlisted)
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
        )
    else:
        notifier.send(
            title="EOD Scan Complete: 0 Setups Today",
            message=f"Scanned {len(candles_map)} liquid NSE F&O stocks (VIX {india_vix}). No A+ setups matched all 5 gates.",
            priority=2,
            tags="white_check_mark",
        )

    print(f"=== EOD Scan Complete: {len(shortlisted)} candidates saved to {storage.queue_path} ===")
    return shortlisted


if __name__ == "__main__":
    run_eod_scan()
