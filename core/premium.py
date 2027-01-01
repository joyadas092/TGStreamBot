"""Premium Subscription, Multi-Plan Catalog & Payment helpers for StreamWebBot.

Supports:
- 1 Month / 3 Months / 6 Months plans (editable live in /admin or /setplan)
- Telegram Stars (XTR) native checkout
- Razorpay Hosted Payment Link (INR UPI / Card / GPay / Paytm)
- PayPal REST v2 Orders Checkout (USD — ported from CourseSellBot)
- Live ON/OFF toggles & plan overrides controlled in /admin via MongoDB settings
"""

from __future__ import annotations

import asyncio
import base64
import copy
import datetime as dt_mod
import json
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
PAYMENT_SESSION_TTL = 15 * 60
_IST = dt_mod.timezone(dt_mod.timedelta(hours=5, minutes=30))

_PAYPAL_TOKEN_CACHE: dict[str, Any] = {"token": "", "expires_at": 0.0, "client_id": ""}
_IN_FLIGHT_VERIFICATIONS: set[str] = set()
_USER_LOCKS: dict[int, asyncio.Lock] = {}


def _get_user_lock(user_id: int) -> asyncio.Lock:
    uid = int(user_id)
    lock = _USER_LOCKS.get(uid)
    if lock is None:
        lock = asyncio.Lock()
        _USER_LOCKS[uid] = lock
    return lock


def default_premium_plans(config: Config) -> list[dict[str, Any]]:
    """Default 1m / 3m / 6m plans anchored around the configured 1-month base price."""
    base_days = max(1, int(getattr(config, "premium_days", 30) or 30))
    base_inr = max(1, int(getattr(config, "premium_price_inr", 99) or 99))
    base_stars = max(1, int(getattr(config, "premium_price_stars", 69) or 69))
    base_usd = max(0.5, round(float(getattr(config, "premium_price_usd", 2.0) or 2.0), 2))
    return [
        {
            "plan_id": "1m",
            "label": "1 Month",
            "days": base_days,
            "price_inr": base_inr,
            "stars": base_stars,
            "price_usd": base_usd,
            "enabled": True,
        },
        {
            "plan_id": "3m",
            "label": "3 Months",
            "days": 90,
            "price_inr": 249,
            "stars": 179,
            "price_usd": 5.0,
            "enabled": True,
        },
        {
            "plan_id": "6m",
            "label": "6 Months",
            "days": 180,
            "price_inr": 449,
            "stars": 329,
            "price_usd": 9.0,
            "enabled": True,
        },
    ]


def default_payment_config() -> dict[str, Any]:
    return {
        "enabled": True,
        "stars_enabled": True,
        "razorpay_enabled": True,
        "paypal_enabled": True,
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


def _sanitize_plans(raw_plans: Any, fallback: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(raw_plans, list) or not raw_plans:
        return fallback
    by_id: dict[str, dict[str, Any]] = {}
    for p in raw_plans:
        if isinstance(p, dict) and p.get("plan_id"):
            by_id[str(p["plan_id"]).strip().lower()] = p

    out: list[dict[str, Any]] = []
    for base in fallback:
        pid = base["plan_id"]
        ov = by_id.get(pid, {})
        out.append({
            "plan_id": pid,
            "label": str(ov.get("label") or base["label"])[:32],
            "days": max(1, int(ov.get("days") or base["days"])),
            "price_inr": max(1, int(ov.get("price_inr") or base["price_inr"])),
            "stars": max(1, int(ov.get("stars") or base["stars"])),
            "price_usd": max(0.5, round(float(ov.get("price_usd") or base["price_usd"]), 2)),
            "enabled": bool(ov.get("enabled", base["enabled"])),
        })
    return out


async def get_premium_plans(
    db: Database | None,
    config: Config,
    *,
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    pay_cfg = await get_payment_config(db)
    defaults = default_premium_plans(config)
    plans = _sanitize_plans(pay_cfg.get("plans"), defaults)
    if enabled_only:
        return [copy.deepcopy(p) for p in plans if p.get("enabled", True)]
    return [copy.deepcopy(p) for p in plans]


async def get_plan_by_id(
    db: Database | None,
    config: Config,
    plan_id: str,
    *,
    enabled_only: bool = True,
) -> dict[str, Any] | None:
    pid = (plan_id or "").strip().lower()
    plans = await get_premium_plans(db, config, enabled_only=enabled_only)
    return next((p for p in plans if p["plan_id"] == pid), None)


async def update_premium_plan(
    db: Database,
    config: Config,
    plan_id: str,
    updates: dict[str, Any],
) -> dict[str, Any] | None:
    pid = (plan_id or "").strip().lower()
    plans = await get_premium_plans(db, config, enabled_only=False)
    target = next((p for p in plans if p["plan_id"] == pid), None)
    if target is None:
        return None
    if "days" in updates:
        target["days"] = max(1, int(updates["days"]))
    if "price_inr" in updates:
        target["price_inr"] = max(1, int(updates["price_inr"]))
    if "stars" in updates:
        target["stars"] = max(1, int(updates["stars"]))
    if "price_usd" in updates:
        target["price_usd"] = max(0.5, round(float(updates["price_usd"]), 2))
    if "label" in updates and str(updates["label"]).strip():
        target["label"] = str(updates["label"]).strip()[:32]
    if "enabled" in updates:
        target["enabled"] = bool(updates["enabled"])
    await update_payment_config(db, {"plans": plans})
    return target


def format_usd(amount: float) -> str:
    val = round(float(amount or 0), 2)
    return f"{int(val)}" if val.is_integer() else f"{val:.2f}"


def format_expiry_ist(timestamp: float | None) -> str:
    if not timestamp or timestamp <= 0:
        return "N/A"
    dt = dt_mod.datetime.fromtimestamp(float(timestamp), tz=_IST)
    return dt.strftime("%d %b %Y, %I:%M %p IST")


def is_razorpay_configured(config: Config) -> bool:
    return bool(config.razorpay_key_id and config.razorpay_key_secret)


def is_paypal_configured(config: Config) -> bool:
    return bool(getattr(config, "paypal_client_id", "") and getattr(config, "paypal_client_secret", ""))


def _razorpay_auth_header(config: Config) -> str:
    raw = f"{config.razorpay_key_id}:{config.razorpay_key_secret}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _paypal_base_url(config: Config) -> str:
    mode = str(getattr(config, "paypal_mode", "live") or "live").strip().lower()
    return "https://api-m.sandbox.paypal.com" if mode == "sandbox" else "https://api-m.paypal.com"


async def _paypal_get_access_token(config: Config) -> str:
    """Fetch & cache PayPal OAuth2 client_credentials token (CourseSellBot REST v2 pattern)."""
    cid = str(getattr(config, "paypal_client_id", "") or "").strip()
    csec = str(getattr(config, "paypal_client_secret", "") or "").strip()
    if not cid or not csec:
        raise RuntimeError("PayPal credentials are not configured.")

    now = time.time()
    if (
        _PAYPAL_TOKEN_CACHE["token"]
        and _PAYPAL_TOKEN_CACHE.get("client_id") == cid
        and float(_PAYPAL_TOKEN_CACHE.get("expires_at") or 0.0) > now + 60
    ):
        return str(_PAYPAL_TOKEN_CACHE["token"])

    auth_bytes = base64.b64encode(f"{cid}:{csec}".encode("utf-8")).decode("ascii")
    headers = {
        "Authorization": f"Basic {auth_bytes}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    async with create_http_session(timeout=aiohttp.ClientTimeout(total=20)) as session:
        async with session.post(
            f"{_paypal_base_url(config)}/v1/oauth2/token",
            headers=headers,
            data={"grant_type": "client_credentials"},
        ) as resp:
            body = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"PayPal OAuth error: {resp.status} {body[:200]}")
            data = json.loads(body)
            token = str(data.get("access_token") or "")
            if not token:
                raise RuntimeError("PayPal OAuth returned empty access_token")
            expires_in = int(data.get("expires_in", 3600))
            _PAYPAL_TOKEN_CACHE["token"] = token
            _PAYPAL_TOKEN_CACHE["expires_at"] = now + expires_in
            _PAYPAL_TOKEN_CACHE["client_id"] = cid
            return token


async def create_razorpay_link(
    config: Config,
    db: Database,
    user_id: int,
    first_name: str = "",
    username: str = "",
    plan: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Create a Razorpay Hosted Payment Link for the selected plan."""
    if not is_razorpay_configured(config):
        return None

    chosen = plan or default_premium_plans(config)[0]
    days = int(chosen["days"])
    price_inr = int(chosen["price_inr"])
    plan_id = str(chosen["plan_id"])
    plan_label = str(chosen["label"])

    pay_ref = f"RZP_{uuid.uuid4().hex[:10].upper()}"
    amount_paise = price_inr * 100
    payload = {
        "amount": amount_paise,
        "currency": "INR",
        "accept_partial": False,
        "description": f"{config.app_brand_name} {plan_label} ({days} Days)",
        "reference_id": pay_ref,
        "customer": {"name": (first_name or f"User {user_id}")[:60]},
        "notes": {
            "user_id": str(user_id),
            "username": username or "",
            "pay_ref": pay_ref,
            "plan_id": plan_id,
            "days": str(days),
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
                    "plan_id": plan_id,
                    "plan_label": plan_label,
                    "amount": float(price_inr),
                    "currency": "INR",
                    "days": days,
                    "status": "pending",
                    "created_at": time.time(),
                    "metadata": {
                        "payment_link_id": plink_id,
                        "expires_at": time.time() + PAYMENT_SESSION_TTL,
                    },
                })
                return {
                    "pay_ref": pay_ref,
                    "payment_link_id": plink_id,
                    "short_url": short_url,
                    "plan": chosen,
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


async def create_paypal_order(
    config: Config,
    db: Database,
    user_id: int,
    first_name: str = "",
    username: str = "",
    plan: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Create a PayPal REST v2 CAPTURE order (CourseSellBot setup) for the selected USD plan."""
    if not is_paypal_configured(config):
        return None

    chosen = plan or default_premium_plans(config)[0]
    days = int(chosen["days"])
    price_usd = round(float(chosen["price_usd"]), 2)
    plan_id = str(chosen["plan_id"])
    plan_label = str(chosen["label"])

    pay_ref = f"PP_{uuid.uuid4().hex[:10].upper()}"
    try:
        token = await _paypal_get_access_token(config)
        payload = {
            "intent": "CAPTURE",
            "purchase_units": [
                {
                    "reference_id": pay_ref,
                    "custom_id": f"{user_id}:{pay_ref}",
                    "description": f"{config.app_brand_name} {plan_label} ({days}d)"[:120],
                    "amount": {
                        "currency_code": "USD",
                        "value": f"{price_usd:.2f}",
                    },
                }
            ],
            "application_context": {
                "brand_name": f"{config.app_brand_name} VIP"[:127],
                "landing_page": "NO_PREFERENCE",
                "user_action": "PAY_NOW",
            },
        }
        async with create_http_session(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(
                f"{_paypal_base_url(config)}/v2/checkout/orders",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=payload,
            ) as resp:
                body = await resp.text()
                if resp.status >= 400:
                    logger.warning("PayPal order creation failed (%s): %s", resp.status, body[:200])
                    return None
                data = json.loads(body)

        order_id = str(data.get("id") or "")
        links = data.get("links") or []
        approve_url = next((str(l.get("href") or "") for l in links if l.get("rel") == "approve"), "")
        if not order_id or not approve_url:
            logger.warning("PayPal response missing order id / approve URL: %s", data)
            return None

        await db.create_payment_record({
            "pay_ref": pay_ref,
            "user_id": int(user_id),
            "username": username or "",
            "first_name": first_name or "",
            "gateway": "paypal",
            "gateway_ref": order_id,
            "plan_id": plan_id,
            "plan_label": plan_label,
            "amount": price_usd,
            "currency": "USD",
            "days": days,
            "status": "pending",
            "created_at": time.time(),
            "metadata": {
                "paypal_order_id": order_id,
                "expires_at": time.time() + PAYMENT_SESSION_TTL,
            },
        })
        return {
            "pay_ref": pay_ref,
            "order_id": order_id,
            "approve_url": approve_url,
            "plan": chosen,
        }
    except Exception as exc:
        logger.warning("PayPal order error: %s", exc)
        return None


async def verify_paypal_order(config: Config, order_id: str) -> dict[str, Any]:
    """Check PayPal v2 order status and capture if APPROVED (with 422 fallback from CourseSellBot)."""
    if not is_paypal_configured(config) or not order_id:
        return {"paid": False, "status": "unavailable", "payment_id": ""}
    try:
        token = await _paypal_get_access_token(config)
        base_url = _paypal_base_url(config)
        hdrs = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        async with create_http_session(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.get(f"{base_url}/v2/checkout/orders/{order_id}", headers=hdrs) as resp:
                body = await resp.text()
                if resp.status >= 400:
                    return {"paid": False, "status": f"http_{resp.status}", "payment_id": ""}
                info = json.loads(body)

            status = str(info.get("status") or "").upper()
            if status == "APPROVED":
                async with session.post(f"{base_url}/v2/checkout/orders/{order_id}/capture", headers=hdrs, json={}) as cap:
                    cap_body = await cap.text()
                    if cap.status == 422:
                        async with session.get(f"{base_url}/v2/checkout/orders/{order_id}", headers=hdrs) as reget:
                            if reget.status < 400:
                                info = json.loads(await reget.text())
                                status = str(info.get("status") or "").upper()
                    elif cap.status < 400:
                        info = json.loads(cap_body)
                        status = str(info.get("status") or "").upper()

            if status in ("COMPLETED", "APPROVED"):
                pu = (info.get("purchase_units") or [{}])[0]
                caps = (pu.get("payments") or {}).get("captures") or []
                cap_id = str(caps[0].get("id") or "") if caps else ""
                return {"paid": True, "status": status.lower(), "payment_id": cap_id or order_id}
            return {"paid": False, "status": status.lower() or "created", "payment_id": ""}
    except Exception as exc:
        logger.warning("PayPal verify error (%s): %s", order_id, exc)
        return {"paid": False, "status": "error", "payment_id": ""}


async def verify_and_fulfill_gateway_payment(
    config: Config,
    db: Database,
    pay_ref: str,
    *,
    ignore_expiry: bool = False,
) -> dict[str, Any]:
    """Idempotently verify a Razorpay Link or PayPal Order and grant premium if paid."""
    if pay_ref in _IN_FLIGHT_VERIFICATIONS:
        return {"outcome": "in_flight"}
    _IN_FLIGHT_VERIFICATIONS.add(pay_ref)
    try:
        rec = await db.get_payment_record(pay_ref)
        if not rec:
            return {"outcome": "not_found"}
        uid = int(rec["user_id"])
        async with _get_user_lock(uid):
            rec = await db.get_payment_record(pay_ref)
            if not rec:
                return {"outcome": "not_found"}
            if rec.get("status") == "paid":
                return {"outcome": "already_paid", "record": rec}
            if rec.get("status") == "cancelled":
                return {"outcome": "cancelled", "record": rec}

            gateway = str(rec.get("gateway") or "").lower()
            meta = rec.get("metadata") or {}
            gateway_ref = str(rec.get("gateway_ref") or meta.get("paypal_order_id") or meta.get("payment_link_id") or "")

            if gateway == "paypal":
                res = await verify_paypal_order(config, gateway_ref)
            elif gateway == "razorpay":
                res = await verify_razorpay_link(config, gateway_ref)
            else:
                return {"outcome": "unsupported", "record": rec}

            if not res.get("paid"):
                exp_at = float(meta.get("expires_at") or 0.0)
                if not ignore_expiry and exp_at and time.time() > exp_at:
                    return {"outcome": "expired", "status": res.get("status", "expired"), "record": rec}
                return {"outcome": "not_paid", "status": res.get("status", "pending"), "record": rec}

            payment_id = str(res.get("payment_id") or pay_ref)
            if await db.is_payment_id_already_fulfilled(payment_id, exclude_pay_ref=pay_ref):
                return {"outcome": "duplicate", "record": rec}

            claimed = await db.claim_payment_record(pay_ref, payment_id)
            if not claimed:
                return {"outcome": "already_paid", "record": rec}

            days = int(rec.get("days") or config.premium_days)
            until_ts = await db.grant_premium(uid, days, gateway, payment_id)
            updated = await db.get_payment_record(pay_ref) or rec
            return {
                "outcome": "paid",
                "record": updated,
                "until_ts": until_ts,
                "payment_id": payment_id,
            }
    finally:
        _IN_FLIGHT_VERIFICATIONS.discard(pay_ref)
