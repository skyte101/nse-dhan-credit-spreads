import datetime
import os
import pytz
import requests


def _sanitize_header_ascii(text: str) -> str:
    """HTTP headers require Latin-1/ASCII-safe characters; replaces non-ASCII like '₹' with 'INR '."""
    return text.replace("₹", "INR ").encode("ascii", errors="ignore").decode("ascii").strip()


class NtfyNotifier:
    """Ad-free mobile push notification adapter for ntfy.sh."""

    def __init__(self, topic: str | None = None, base_url: str = "https://ntfy.sh"):
        self.topic = (topic if topic is not None else os.environ.get("NTFY_TOPIC", "")).strip()
        self.base_url = base_url.rstrip("/")

    def send(
        self,
        title: str,
        message: str,
        priority: int = 3,
        click_url: str = "",
        tags: str = "chart_with_upwards_trend",
        now_ist: datetime.datetime | None = None,
    ) -> bool:
        if not self.topic:
            print(f"[NTFY SKIPPED - No NTFY_TOPIC set] {title}: {message}")
            return False

        ist = pytz.timezone("Asia/Kolkata")
        current_ist = now_ist if now_ist is not None else datetime.datetime.now(ist)
        effective_priority = max(1, min(5, int(priority)))

        # Cap non-critical notifications (priority <= 4) to silent priority 1 during IST quiet hours (22:00 - 06:59)
        if effective_priority <= 4 and (current_ist.hour >= 22 or current_ist.hour < 7):
            effective_priority = 1

        headers = {
            "Title": _sanitize_header_ascii(title) or "Dhan Credit Spread Alert",
            "Priority": str(effective_priority),
            "Tags": _sanitize_header_ascii(tags),
        }
        if click_url:
            headers["Click"] = click_url.strip()

        try:
            resp = requests.post(
                f"{self.base_url}/{self.topic}",
                data=message.encode("utf-8"),
                headers=headers,
                timeout=15,
            )
            resp.raise_for_status()
            print(f"[NTFY SENT] {title} (Priority {effective_priority})")
            return True
        except Exception as exc:
            print(f"[NTFY ERROR] {exc}")
            return False
