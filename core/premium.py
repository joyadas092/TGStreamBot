"""Premium Subscription & Payment helpers for StreamWebBot.

Supports:
- Telegram Stars (XTR) native checkout (69 Stars / 30 days)
- Razorpay Hosted Payment Link (₹99 INR / 30 days, UPI / Card / GPay / Paytm)
- Live ON/OFF toggles controlled in /admin via MongoDB settings
"""

from __future__ import annotations

import base64
import datetime as dt_mod
import logging
import time
import uuid
from typing import Any

import aiohttp

from config import Config
from .database import Database
from .tmdb import create_http_session

logger = logging.getLogger(__name__)

PAY_SETTINGS_KEY = "payment_config"
_IST = dt_mod.timezone(dt_mod.timedelta(hours=5, minutes=30))


def default_payment_config() -> dict[str, Any]:
    return {
        "enabled": True,
        "stars_enabled": True,
        "razorpay_enabled": True,
    }


async def get_payment_config(db: Database | None) -> dict[str, Any]:
    defaults = default_payment_config()
    if db is None:
        return defaults
    stored = await db.get_setting(PAY_SETTINGS_KEY)
    if not isinstance(stored, dict):
        return defaults
    return {**defaults, **stored}


async def update_payment_config(db: Database, updates: dict[str, Any]) -> dict[str, Any]:
    current = await get_payment_config(db)
    current.update(updates)
    await db.set_setting(PAY_SETTINGS_KEY, current)
    return current


def format_expiry_ist(timestamp: float | None) -> str:
    if not timestamp or timestamp <= 0:
        return "N/A"
    dt = dt_mod.datetime.fromtimestamp(float(timestamp), tz=_IST)
    return dt.strftime("%d %b %Y, %I:%M %p IST")


def is_razorpay_configured(config: Config) -> bool:
    return bool(config.razorpay_key_id and config.razorpay_key_secret)


def _razorpay_auth_header(config: Config) -> str:
    raw = f"{config.razorpay_key_id}:{config.razorpay_key_secret}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


async def create_razorpay_link(
    config: Config,
    db: Database,
    user_id: int,
    first_name: str = "",
    username: str = "",
) -> dict[str, Any] | None:
    """Create a Razorpay Payment Link for ₹99 / 30 days Premium."""
    if not is_razorpay_configured(config):
        return None

    pay_ref = f"RZP_{uuid.uuid4().hex[:10].upper()}"
    amount_paise = int(config.premium_price_inr) * 100
    payload = {
        "amount": amount_paise,
        "currency": "INR",
        "accept_partial": False,
        "description": f"{config.app_brand_name} Premium ({config.premium_days} Days)",
        "reference_id": pay_ref,
        "customer": {
            "name": (first_name or f"User {user_id}")[:60],
        },
        "notes": {
            "user_id": str(user_id),
            "username": username or "",
            "pay_ref": pay_ref,
            "days": str(config.premium_days),
        },
    }

    try:
        async with create_http_session(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post(
                "https://api.razorpay.com/v1/payment_links",
                json=payload,
                headers={
                    "Authorization": _razorpay_auth_header(config),
                    "Content-Type": "application/json",
                },
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status not in (200, 201) or not data.get("short_url"):
                    logger.warning("Razorpay link creation failed (%s): %s", resp.status, data)
                    return None

                plink_id = str(data["id"])
                short_url = str(data["short_url"])
                await db.create_payment_record({
                    "pay_ref": pay_ref,
                    "user_id": int(user_id),
                    "username": username or "",
                    "first_name": first_name or "",
                    "gateway": "razorpay",
                    "gateway_ref": plink_id,
                    "amount": float(config.premium_price_inr),
                    "currency": "INR",
                    "days": int(config.premium_days),
                    "status": "pending",
                    "created_at": time.time(),
                })
                return {
                    "pay_ref": pay_ref,
                    "payment_link_id": plink_id,
                    "short_url": short_url,
                }
    except Exception as exc:
        logger.warning("Razorpay API error: %s", exc)
        return None


async def verify_razorpay_link(config: Config, payment_link_id: str) -> dict[str, Any]:
    """Fetch live Razorpay payment link status."""
    if not is_razorpay_configured(config) or not payment_link_id:
        return {"paid": False, "status": "unavailable"}
    try:
        async with create_http_session(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(
                f"https://api.razorpay.com/v1/payment_links/{payment_link_id}",
                headers={"Authorization": _razorpay_auth_header(config)},
            ) as resp:
                data = await resp.json(content_type=None)
                status = str(data.get("status") or "").lower()
                paid = status == "paid"
                payments = data.get("payments") or []
                payment_id = str(payments[0].get("payment_id") or "") if payments else payment_link_id
                return {"paid": paid, "status": status, "payment_id": payment_id}
    except Exception as exc:
        logger.warning("Razorpay verify error (%s): %s", payment_link_id, exc)
        return {"paid": False, "status": "error"}
