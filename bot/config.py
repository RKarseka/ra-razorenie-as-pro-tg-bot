"""Bot configuration — all values come from environment variables."""

import os
import re
from dataclasses import dataclass, field
from datetime import time


def _visit_deadline() -> time:
    value = os.environ.get("VISIT_DEADLINE", "22:30")
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("VISIT_DEADLINE must be in HH:MM format (Minsk time)")
    return time.fromisoformat(value)


@dataclass
class Config:
    bot_token: str = field(default_factory=lambda: os.environ["BOT_TOKEN"])
    # Telegram user IDs allowed to use the bot (comma-separated). First entry = owner.
    allowed_users: set[int] = field(
        default_factory=lambda: {
            int(x) for x in os.environ["ALLOWED_USER_IDS"].split(",") if x.strip()
        }
    )
    # "polling" (default, no public endpoint needed) or "webhook" (needs
    # WEBHOOK_BASE_URL — public HTTPS, e.g. Cloudflare/Tailscale Funnel).
    mode: str = os.environ.get("MODE", "polling")
    # Public HTTPS base URL Telegram calls (webhook mode only).
    webhook_base_url: str | None = field(
        default_factory=lambda: os.environ.get("WEBHOOK_BASE_URL")
    )
    webhook_path: str = "/webhook"
    webhook_host: str = os.environ.get("WEBHOOK_HOST", "0.0.0.0")
    webhook_port: int = int(os.environ.get("WEBHOOK_PORT", "8080"))

    # ADB endpoint of the duty phone, e.g. "192.168.1.50:5555"
    device_serial: str = field(
        default_factory=lambda: os.environ.get("DEVICE_SERIAL", "192.168.1.50:5555")
    )
    # Lock-screen PIN the bot types on wake (leave empty if none).
    device_pin: str = field(
        default_factory=lambda: os.environ.get("DEVICE_PIN", "")
    )

    allsports_pkg: str = "by.allsports.holder"
    fakegps_pkg: str = "com.lexa.fakegps"

    visit_deadline: time = field(default_factory=_visit_deadline)
    db_path: str = os.environ.get("DB_PATH", "places.db")


config = Config()
