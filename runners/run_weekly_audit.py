import datetime
from pathlib import Path
import pytz
from adapters.market_data_yf import MarketDataAdapter
from adapters.notifier_ntfy import NtfyNotifier
from adapters.storage_csv import CsvStorageAdapter
from config import get_github_repo_review_url
from core.telemetry import (
    WeeklyAuditSummary,
    compute_weekly_audit_summary,
    grade_shadow_outcome,
    render_weekly_markdown_report,
    render_weekly_ntfy_bullets,
)


def run_weekly_audit(
    market: MarketDataAdapter | None = None,
    storage: CsvStorageAdapter | None = None,
    notifier: NtfyNotifier | None = None,
    now_ist: datetime.datetime | None = None,
    reports_dir: Path | str = Path("reports"),
) -> WeeklyAuditSummary:
    market = market or MarketDataAdapter()
    storage = storage or CsvStorageAdapter()
    notifier = notifier or NtfyNotifier()

    ist = pytz.timezone("Asia/Kolkata")
    current_ist = now_ist if now_ist is not None else datetime.datetime.now(ist)
    today_str = current_ist.strftime("%Y-%m-%d")

    print(f"=== Weekly System & Alpha Audit Started ({current_ist.strftime('%Y-%m-%d %H:%M IST')}) ===")

    # 1. Load shadow outcomes and grade any OPEN rows that have reached target_expiry
    shadow_records = storage.load_shadow_outcomes()
    expired_open_symbols = sorted({
        r.symbol for r in shadow_records
        if r.status.upper() == "OPEN" and r.target_expiry <= today_str
    })

    history_cache = {}
    for sym in expired_open_symbols:
        history_cache[sym] = market.fetch_symbol_daily_history(sym, period="6mo")

    shadow_changed = False
    for rec in shadow_records:
        if rec.status.upper() == "OPEN" and rec.target_expiry <= today_str:
            before_status = rec.status
            grade_shadow_outcome(rec, history_cache.get(rec.symbol), as_of_date_str=today_str)
            if rec.status != before_status:
                shadow_changed = True

    if shadow_changed:
        storage.save_shadow_outcomes(shadow_records)
        print("Updated expired shadow outcomes in data/shadow_outcomes.csv.")

    # 2. Load telemetry runs & trading journal, then compute weekly diagnostic summary
    telemetry_runs = storage.load_telemetry_runs()
    journal_records = storage.load_journal_records()

    summary = compute_weekly_audit_summary(
        telemetry_runs=telemetry_runs,
        shadow_records=shadow_records,
        journal_records=journal_records,
        as_of_date_str=today_str,
        lookback_days=7,
    )

    # 3. Write Markdown report to reports/weekly_YYYY-MM-DD.md
    out_dir = Path(reports_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / f"weekly_{today_str}.md"
    report_path.write_text(render_weekly_markdown_report(summary), encoding="utf-8")
    print(f"Saved weekly diagnostic report to {report_path}")

    # 4. Send 5-bullet mobile summary via ntfy.sh
    bullets_msg = render_weekly_ntfy_bullets(summary)
    notifier.send(
        title=f"Weekly Credit Spread Audit ({today_str})",
        message=bullets_msg,
        priority=3,
        click_url=get_github_repo_review_url(),
        tags="bar_chart,memo",
        now_ist=current_ist,
    )

    print("=== Weekly Audit Complete ===")
    return summary


if __name__ == "__main__":
    run_weekly_audit()