import datetime
import pytz
from adapters.broker_dhan import DhanBrokerAdapter
from adapters.notifier_ntfy import NtfyNotifier
from adapters.storage_csv import CsvStorageAdapter
from config import DRY_RUN
from core.lifecycle_rules import evaluate_open_spread
from core.models import FillRecord, LifecycleAlert


def run_intraday_monitor(
    broker: DhanBrokerAdapter | None = None,
    storage: CsvStorageAdapter | None = None,
    notifier: NtfyNotifier | None = None,
    now_ist: datetime.datetime | None = None,
) -> list[LifecycleAlert]:
    broker = broker or DhanBrokerAdapter(dry_run=DRY_RUN)
    storage = storage or CsvStorageAdapter()
    notifier = notifier or NtfyNotifier()

    ist = pytz.timezone("Asia/Kolkata")
    now_ist = now_ist or datetime.datetime.now(ist)
    today_dt = now_ist.date()
    print(f"=== Intraday Lifecycle Monitor Started ({now_ist.strftime('%Y-%m-%d %H:%M IST')}) ===")

    records = storage.load_journal_records()
    open_records = [r for r in records if r.status.strip().upper() == "OPEN"]
    if not open_records:
        print("No OPEN positions in trading journal.")
        return []

    broker.connect()
    live_positions = broker.get_positions_by_security_id()
    today_exit_fills = broker.get_today_exit_fills_by_security_id()

    updated_records: list[FillRecord] = []
    all_alerts: list[LifecycleAlert] = []

    for rec in records:
        if rec.status.strip().upper() != "OPEN":
            updated_records.append(rec)
            continue

        new_rec, alerts = evaluate_open_spread(
            record=rec,
            today=today_dt,
            live_positions_by_sec_id=live_positions,
            today_exit_fills_by_sec_id=today_exit_fills,
        )
        updated_records.append(new_rec)
        all_alerts.extend(alerts)

    storage.save_journal_records(updated_records)

    for alert in all_alerts:
        print(f"[ALERT - {alert.alert_type}] {alert.message}")
        notifier.send(
            title=f"{'URGENT: ' if alert.urgent else ''}{alert.alert_type} ({alert.symbol})",
            message=alert.message,
            priority=5 if alert.urgent else 4,
            tags="rotating_light" if alert.urgent else "bell,chart_with_upwards_trend",
        )

    print(f"=== Intraday Monitor Complete: {len(open_records)} open checked, {len(all_alerts)} alerts emitted ===")
    return all_alerts


if __name__ == "__main__":
    run_intraday_monitor()
