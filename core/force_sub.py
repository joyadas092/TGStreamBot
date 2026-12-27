"""Standalone Force Subscribe engine for StreamWebBot.

Adapted from ImoviesMagicBot/moviebotV10/autofilter_bot/bot/force_sub.py:
- Supports multiple public & private auth channels
- Pending ChatJoinRequest immediately authorizes the user
- Bot API HTTP fallback when Pyrogram peer cache misses
- Purges consumed/banned join requests on member updates
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import urlparse

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import UserNotParticipant
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import Config
from .database import Database
from .tmdb import create_http_session

logger = logging.getLogger(__name__)

_chat_id_cache: dict[str, int] = {}
_chat_title_cache: dict[str, str] = {}
_chat_url_cache: dict[str, str] = {}


def _join_url_for(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    if raw.startswith("@"):
        return f"https://t.me/{raw.lstrip('@')}"
    if raw.startswith("-100"):
        return ""
    return f"https://t.me/{raw}"


def _chat_ref_for(raw: str) -> str | int | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.startswith("-100") and raw[1:].isdigit():
        return int(raw)
    if raw.startswith("@"):
        return raw
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        path = (parsed.path or "").strip("/")
        if not path or path.startswith("+"):
            return None
        return f"@{path.split('/')[0]}"
    if raw.startswith("+"):
        return None
    return f"@{raw}"


FSUB_SETTINGS_KEY = "force_sub_config"


def default_fsub_config(config: Config) -> dict[str, Any]:
    return {
        "enabled": True,
        "check_admins": bool(config.force_sub_check_admins),
        "channels": list(config.auth_channels),
        "invite_urls": list(config.auth_channel_invite_urls),
    }


async def get_fsub_config(db: Database | None, config: Config) -> dict[str, Any]:
    defaults = default_fsub_config(config)
    if db is None:
        return defaults
    stored = await db.get_setting(FSUB_SETTINGS_KEY)
    if not isinstance(stored, dict):
        return defaults
    return {**defaults, **stored}


async def update_fsub_config(db: Database, config: Config, updates: dict[str, Any]) -> dict[str, Any]:
    current = await get_fsub_config(db, config)
    current.update(updates)
    await db.set_setting(FSUB_SETTINGS_KEY, current)
    return current


def get_targets(config: Config, override_channels: list[str] | None = None, override_invites: list[str] | None = None) -> list[dict[str, Any]]:
    channels = override_channels if override_channels is not None else list(config.auth_channels)
    invites = override_invites if override_invites is not None else list(config.auth_channel_invite_urls)
    targets: list[dict[str, Any]] = []
    for idx, raw in enumerate(channels):
        raw_str = str(raw).strip()
        if not raw_str:
            continue
        invite = str(invites[idx]) if idx < len(invites) else ""
        targets.append({
            "index": idx,
            "raw": raw_str,
            "ref": _chat_ref_for(raw_str),
            "url": invite.strip() or _join_url_for(raw_str),
        })
    return targets


async def _get_chat_id(client: Client, target: dict[str, Any]) -> int | None:
    ref = target.get("ref")
    if ref is None:
        return None
    if isinstance(ref, int):
        return ref
    raw = target["raw"]
    if raw in _chat_id_cache:
        return _chat_id_cache[raw]
    try:
        chat = await client.get_chat(ref)
        cid = int(getattr(chat, "id", 0) or 0)
        if cid:
            _chat_id_cache[raw] = cid
            return cid
    except Exception:
        pass
    return None


async def _bot_api_check_member(bot_token: str, chat_ref: int | str, user_id: int) -> str | None:
    if not bot_token:
        return None
    try:
        async with create_http_session() as session:
            url = f"https://api.telegram.org/bot{bot_token}/getChatMember"
            async with session.get(url, params={"chat_id": str(chat_ref), "user_id": int(user_id)}) as resp:
                data = await resp.json(content_type=None)
                if not data.get("ok"):
                    desc = str(data.get("description") or "").lower()
                    if "user not found" in desc or "participant" in desc:
                        return "left"
                    return None
                status = str((data.get("result") or {}).get("status") or "").lower()
                if status in ("creator", "administrator", "member", "restricted"):
                    return "active"
                if status == "kicked":
                    return "banned"
                if status == "left":
                    return "left"
    except Exception:
        pass
    return None


async def is_subscribed(client: Client, user_id: int, target: dict[str, Any], config: Config, db: Database) -> bool:
    chat_ref = target.get("ref")
    if chat_ref is None:
        return True

    cid = await _get_chat_id(client, target)
    uid = int(user_id)
    pyrogram_error = False

    try:
        member = await client.get_chat_member(chat_ref, uid)
        if member.status not in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
            if cid:
                await db.delete_join_request(uid, cid)
            return True
        if member.status == ChatMemberStatus.BANNED:
            if cid:
                await db.delete_join_request(uid, cid)
            return False
    except UserNotParticipant:
        pass
    except Exception as exc:
        pyrogram_error = True
        logger.debug("get_chat_member fallback for %s (%s): %s", chat_ref, uid, exc)

    if pyrogram_error:
        res = await _bot_api_check_member(config.bot_token, chat_ref, uid)
        if res == "active":
            if cid:
                await db.delete_join_request(uid, cid)
            return True
        if res == "banned":
            if cid:
                await db.delete_join_request(uid, cid)
            return False

    if cid and await db.has_join_request(uid, cid, max_age_seconds=config.force_sub_request_ttl_seconds):
        return True

    return False


async def get_missing_channels(client: Client, user_id: int, config: Config, db: Database) -> list[dict[str, Any]]:
    if not user_id:
        return []
    fsub = await get_fsub_config(db, config)
    if not fsub.get("enabled", True):
        return []
    if not fsub.get("check_admins", True) and int(user_id) in config.admins:
        return []
    targets = get_targets(config, fsub.get("channels"), fsub.get("invite_urls"))
    if not targets:
        return []

    results = await asyncio.gather(
        *[is_subscribed(client, user_id, t, config, db) for t in targets],
        return_exceptions=True,
    )
    return [t for t, ok in zip(targets, results) if ok is not True]


async def get_target_url(client: Client, target: dict[str, Any]) -> str:
    url = (target.get("url") or "").strip()
    if url.startswith(("http://", "https://")):
        return url
    raw = target["raw"]
    if raw in _chat_url_cache:
        return _chat_url_cache[raw]
    ref = target.get("ref")
    if ref is None:
        return ""
    link = ""
    try:
        chat = await client.get_chat(ref)
        link = (getattr(chat, "invite_link", "") or "").strip()
        if not link and getattr(chat, "username", None):
            link = f"https://t.me/{chat.username}"
    except Exception:
        pass
    if not link:
        try:
            link = (await client.export_chat_invite_link(ref) or "").strip()
        except Exception:
            pass
    if link:
        _chat_url_cache[raw] = link
    return link


async def get_target_title(client: Client, target: dict[str, Any]) -> str:
    raw = target["raw"]
    if raw in _chat_title_cache:
        return _chat_title_cache[raw]
    title = ""
    ref = target.get("ref")
    if ref is not None:
        try:
            chat = await client.get_chat(ref)
            title = (getattr(chat, "title", "") or "").strip()
        except Exception:
            pass
    if not title:
        title = raw if raw.startswith("@") else f"Channel {target['index'] + 1}"
    _chat_title_cache[raw] = title
    return title


async def build_force_sub_keyboard(
    client: Client,
    missing: list[dict[str, Any]],
    retry_payload: str = "home",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    is_multi = len(missing) > 1
    for idx, t in enumerate(missing, start=1):
        url = await get_target_url(client, t)
        if not url:
            continue
        label = f"📢 Join Channel {idx}" if is_multi else "📢 Join Updates Channel"
        rows.append([InlineKeyboardButton(label, url=url)])
    safe_payload = (retry_payload or "home").strip()[:50]
    rows.append([InlineKeyboardButton("🔄 Refresh / Try Again", callback_data=f"fsub_try:{safe_payload}")])
    return InlineKeyboardMarkup(rows)


def force_sub_text(first_name: str = "Friend") -> str:
    return (
        f"👋 **Hello {first_name}!**\n\n"
        "⚠️ **Please join our updates channel to stream movies & series!**\n"
        "Join (or send a join request), then tap **🔄 Refresh / Try Again** below.\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "⚠️ **मूवी स्ट्रीम करने के लिए हमारे चैनल को जॉइन करें!**\n"
        "चैनल जॉइन करें या रिक्वेस्ट भेजें, फिर **🔄 Refresh / Try Again** दबाएँ।"
    )
