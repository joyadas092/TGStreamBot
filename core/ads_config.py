"""Runtime-configurable Monetag Telegram Mini App ad settings (MongoDB backed).

NOTE: Rewarded Popup is intentionally NOT supported/enabled per project requirements.
Only Rewarded Interstitial (time-based: every / 6h / 12h / 24h) and In-App Interstitial
are configurable and controllable live from /admin.
"""

from __future__ import annotations

from typing import Any

from config import Config
from .database import Database

SETTINGS_KEY = "monetag_config"

REWARDED_MODES = ("every", "6h", "12h", "24h")
INAPP_CAPPING_CHOICES = (0.17, 0.5, 1.0, 6.0)  # hours (~10m, 30m, 1h, 6h)
INAPP_FREQ_CHOICES = (1, 2, 3)
PLAYER_FIRST_AD_CHOICES = (60, 120, 180, 300, 600, 900)  # 1m, 2m, 3m, 5m, 10m, 15m
PLAYER_REPEAT_AD_CHOICES = (300, 600, 900, 1200, 1800)  # 5m, 10m, 15m, 20m, 30m

REWARDED_MODE_LABELS = {
    "every": "Every Play",
    "6h": "Once per 6 Hours",
    "12h": "Once per 12 Hours",
    "24h": "Once per 24 Hours",
}


def default_monetag_config(config: Config) -> dict[str, Any]:
    return {
        "enabled": True,
        "zone_id": config.monetag_zone_id,
        "sdk_func": config.monetag_sdk_func,
        "rewarded_enabled": True,
        "rewarded_mode": "6h",
        "player_timer_enabled": True,
        "player_first_ad_seconds": 300,
        "player_repeat_ad_seconds": 900,
        "inapp_enabled": False,
        "inapp_frequency": 2,
        "inapp_capping": 0.5,
        "inapp_interval": 30,
        "inapp_timeout": 5,
    }


async def get_monetag_config(db: Database | None, config: Config) -> dict[str, Any]:
    defaults = default_monetag_config(config)
    if db is None:
        return defaults
    stored = await db.get_setting(SETTINGS_KEY)
    if not isinstance(stored, dict):
        return defaults
    merged = {**defaults, **stored}
    # Always keep zone_id / sdk_func synchronized unless explicitly overridden
    if not merged.get("zone_id"):
        merged["zone_id"] = config.monetag_zone_id
    if not merged.get("sdk_func"):
        merged["sdk_func"] = config.monetag_sdk_func
    if merged.get("rewarded_mode") not in REWARDED_MODES:
        merged["rewarded_mode"] = "6h"
    return merged


async def update_monetag_config(db: Database, config: Config, updates: dict[str, Any]) -> dict[str, Any]:
    current = await get_monetag_config(db, config)
    current.update(updates)
    await db.set_setting(SETTINGS_KEY, current)
    return current


def format_capping_label(hours: float) -> str:
    h = float(hours or 0.5)
    if h < 1:
        return f"{round(h * 60)}m"
    return f"{int(h) if h.is_integer() else h}h"


def format_ad_timer_label(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return "OFF"
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    return f"{mins}m" if rem == 0 else f"{mins}m {rem}s"
