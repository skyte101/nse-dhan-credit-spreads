import os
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
    ) -> bool:
        if not self.topic:
            print(f"[NTFY SKIPPED - No NTFY_TOPIC set] {title}: {message}")
            return False

        headers = {
            "Title": _sanitize_header_ascii(title) or "Dhan Credit Spread Alert",
            "Priority": str(max(1, min(5, int(priority)))),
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
            print(f"[NTFY SENT] {title}")
            return True
        except Exception as exc:
            print(f"[NTFY ERROR] {exc}")
            return False
