"""Lightweight MongoDB (Motor) database with graceful in-memory fallback.

Stores:
- users: Telegram users who interact with the bot (for /stats and /broadcast)
- join_requests: Pending ChatJoinRequest records for private force-sub channels
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)


class Database:
    def __init__(self, uri: str = "", db_name: str = "StreamWebBot") -> None:
        self._uri = uri.strip()
        self._db_name = db_name
        self._client: Any = None
        self._db: Any = None
        self._users_mem: dict[int, dict[str, Any]] = {}
        self._join_reqs_mem: dict[int, dict[int, float]] = {}
        self._settings_mem: dict[str, Any] = {}
        self._history_mem: dict[int, list[dict[str, Any]]] = {}
        self._payments_mem: dict[str, dict[str, Any]] = {}

    async def connect(self) -> None:
        if not self._uri:
            logger.info("DATABASE_URI not set; running with in-memory storage.")
            return
        try:
            from motor.motor_asyncio import AsyncIOMotorClient

            self._client = AsyncIOMotorClient(self._uri, serverSelectionTimeoutMS=5000)
            # Ping to verify connection
            await self._client.admin.command("ping")
            self._db = self._client[self._db_name]
            logger.info("Connected to MongoDB database: %s", self._db_name)
        except Exception as exc:
            logger.warning("MongoDB unavailable (%s); falling back to in-memory storage.", exc)
            self._client = None
            self._db = None

    async def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
            self._db = None

    @property
    def is_mongo_connected(self) -> bool:
        return self._db is not None

    async def upsert_user(
        self,
        user_id: int,
        first_name: str = "",
        username: str | None = None,
        photo_url: str | None = None,
    ) -> dict[str, Any]:
        uid = int(user_id)
        now = time.time()
        existing = self._users_mem.get(uid, {})
        doc = {
            "user_id": uid,
            "first_name": first_name or existing.get("first_name", ""),
            "username": username if username is not None else existing.get("username", ""),
            "last_seen": now,
        }
        if photo_url:
            doc["photo_url"] = photo_url
        merged_mem = {
            "joined_at": existing.get("joined_at", now),
            "is_premium": existing.get("is_premium", False),
            **existing,
            **doc,
        }
        self._users_mem[uid] = merged_mem
        if self._db is None:
            return merged_mem
        try:
            await self._db.users.update_one(
                {"user_id": uid},
                {
                    "$set": doc,
                    "$setOnInsert": {"joined_at": now, "is_premium": False},
                },
                upsert=True,
            )
            saved = await self._db.users.find_one({"user_id": uid}, {"_id": 0})
            if saved:
                self._users_mem[uid] = saved
                return saved
        except Exception as exc:
            logger.debug("upsert_user error: %s", exc)
        return merged_mem

    async def get_user_profile(self, user_id: int) -> dict[str, Any] | None:
        uid = int(user_id)
        if self._db is not None:
            try:
                doc = await self._db.users.find_one({"user_id": uid}, {"_id": 0})
                if doc:
                    self._users_mem[uid] = doc
                    return doc
            except Exception as exc:
                logger.debug("get_user_profile error: %s", exc)
        return self._users_mem.get(uid)

    async def add_watch_history(self, user_id: int, item: dict[str, Any]) -> None:
        uid = int(user_id)
        now = time.time()
        entry = {
            "id": item.get("id"),
            "media_type": item.get("media_type", "movie"),
            "title": str(item.get("title") or "Untitled")[:120],
            "year": str(item.get("year") or ""),
            "rating": float(item.get("rating") or 0),
            "poster": item.get("poster") or "",
            "watched_at": now,
        }
        if not entry["id"]:
            return
        mem = [
            x for x in self._history_mem.get(uid, [])
            if not (x.get("media_type") == entry["media_type"] and str(x.get("id")) == str(entry["id"]))
        ]
        mem.insert(0, entry)
        self._history_mem[uid] = mem[:30]

        if self._db is None:
            return
        try:
            await self._db.watch_history.update_one(
                {"user_id": uid, "media_type": entry["media_type"], "id": entry["id"]},
                {"$set": {**entry, "user_id": uid}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("add_watch_history error: %s", exc)

    async def get_watch_history(self, user_id: int, limit: int = 30) -> list[dict[str, Any]]:
        uid = int(user_id)
        if self._db is not None:
            try:
                out: list[dict[str, Any]] = []
                cursor = self._db.watch_history.find({"user_id": uid}, {"_id": 0}).sort("watched_at", -1).limit(limit)
                async for doc in cursor:
                    out.append(doc)
                if out:
                    self._history_mem[uid] = out
                return out
            except Exception as exc:
                logger.debug("get_watch_history error: %s", exc)
        return self._history_mem.get(uid, [])[:limit]

    async def clear_watch_history(self, user_id: int) -> None:
        uid = int(user_id)
        self._history_mem[uid] = []
        if self._db is None:
            return
        try:
            await self._db.watch_history.delete_many({"user_id": uid})
        except Exception as exc:
            logger.debug("clear_watch_history error: %s", exc)

    async def count_users(self) -> int:
        if self._db is None:
            return len(self._users_mem)
        try:
            return int(await self._db.users.count_documents({}))
        except Exception:
            return len(self._users_mem)

    async def get_all_user_ids(self) -> list[int]:
        if self._db is None:
            return list(self._users_mem.keys())
        try:
            ids: list[int] = []
            async for doc in self._db.users.find({}, {"user_id": 1}):
                uid = doc.get("user_id")
                if uid is not None:
                    ids.append(int(uid))
            return ids
        except Exception:
            return list(self._users_mem.keys())

    async def save_join_request(self, user_id: int, chat_id: int) -> None:
        uid = int(user_id)
        cid = int(chat_id)
        now = time.time()
        self._join_reqs_mem.setdefault(uid, {})[cid] = now
        if self._db is None:
            return
        try:
            await self._db.join_requests.update_one(
                {"user_id": uid, "chat_id": cid},
                {"$set": {"user_id": uid, "chat_id": cid, "created_at": now}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("save_join_request error: %s", exc)

    async def has_join_request(self, user_id: int, chat_id: int, max_age_seconds: int = 0) -> bool:
        uid = int(user_id)
        cid = int(chat_id)
        now = time.time()
        ts = self._join_reqs_mem.get(uid, {}).get(cid)
        if ts is not None:
            if max_age_seconds <= 0 or (now - ts) <= max_age_seconds:
                return True
            self._join_reqs_mem.get(uid, {}).pop(cid, None)

        if self._db is None:
            return False
        try:
            doc = await self._db.join_requests.find_one({"user_id": uid, "chat_id": cid})
            if not doc:
                return False
            created_at = float(doc.get("created_at") or now)
            if max_age_seconds > 0 and (now - created_at) > max_age_seconds:
                await self._db.join_requests.delete_one({"user_id": uid, "chat_id": cid})
                return False
            self._join_reqs_mem.setdefault(uid, {})[cid] = created_at
            return True
        except Exception:
            return False

    async def delete_join_request(self, user_id: int, chat_id: int) -> None:
        uid = int(user_id)
        cid = int(chat_id)
        self._join_reqs_mem.get(uid, {}).pop(cid, None)
        if self._db is None:
            return
        try:
            await self._db.join_requests.delete_many({"user_id": uid, "chat_id": cid})
        except Exception as exc:
            logger.debug("delete_join_request error: %s", exc)

    async def get_setting(self, key: str, default: Any = None) -> Any:
        if key in self._settings_mem:
            return self._settings_mem[key]
        if self._db is None:
            return default
        try:
            doc = await self._db.settings.find_one({"key": key})
            if doc and "value" in doc:
                self._settings_mem[key] = doc["value"]
                return doc["value"]
        except Exception as exc:
            logger.debug("get_setting error: %s", exc)
        return default

    async def set_setting(self, key: str, value: Any) -> None:
        self._settings_mem[key] = value
        if self._db is None:
            return
        try:
            await self._db.settings.update_one(
                {"key": key},
                {"$set": {"key": key, "value": value, "updated_at": time.time()}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("set_setting error: %s", exc)

    # ------------------------------------------------------------------
    # Premium & Payments helpers
    # ------------------------------------------------------------------
    async def grant_premium(
        self,
        user_id: int,
        days: int = 30,
        source: str = "payment",
        payment_id: str = "",
    ) -> float:
        uid = int(user_id)
        now = time.time()
        profile = await self.get_user_profile(uid)
        current_until = float((profile or {}).get("premium_until") or 0.0)
        base = max(now, current_until)
        new_until = base + (int(days) * 86400)
        updates = {
            "is_premium": True,
            "premium_until": new_until,
            "premium_source": source,
            "premium_last_payment_id": payment_id,
            "last_seen": now,
        }
        existing = self._users_mem.get(uid, {"user_id": uid})
        existing.update(updates)
        self._users_mem[uid] = existing
        if self._db is not None:
            try:
                await self._db.users.update_one(
                    {"user_id": uid},
                    {"$set": updates, "$setOnInsert": {"joined_at": now}},
                    upsert=True,
                )
            except Exception as exc:
                logger.warning("grant_premium error: %s", exc)
        return new_until

    async def is_user_premium(self, user_id: int) -> bool:
        profile = await self.get_user_profile(user_id)
        if not profile or not profile.get("is_premium"):
            return False
        until = float(profile.get("premium_until") or 0.0)
        if until and time.time() > until:
            # Expired — mark false cleanly
            profile["is_premium"] = False
            self._users_mem[int(user_id)] = profile
            if self._db is not None:
                try:
                    await self._db.users.update_one(
                        {"user_id": int(user_id)},
                        {"$set": {"is_premium": False}},
                    )
                except Exception:
                    pass
            return False
        return True

    async def count_premium_users(self) -> int:
        now = time.time()
        if self._db is None:
            return sum(
                1 for u in self._users_mem.values()
                if u.get("is_premium") and float(u.get("premium_until") or 0) > now
            )
        try:
            return int(await self._db.users.count_documents({
                "is_premium": True,
                "premium_until": {"$gt": now},
            }))
        except Exception:
            return 0

    async def create_payment_record(self, doc: dict[str, Any]) -> None:
        pay_ref = str(doc["pay_ref"])
        self._payments_mem[pay_ref] = dict(doc)
        if self._db is not None:
            try:
                await self._db.payments.insert_one(dict(doc))
            except Exception as exc:
                logger.warning("create_payment_record error: %s", exc)

    async def get_payment_record(self, pay_ref: str) -> dict[str, Any] | None:
        if self._db is not None:
            try:
                doc = await self._db.payments.find_one({"pay_ref": pay_ref}, {"_id": 0})
                if doc:
                    self._payments_mem[pay_ref] = doc
                    return doc
            except Exception:
                pass
        return self._payments_mem.get(pay_ref)

    async def claim_payment_record(self, pay_ref: str, payment_id: str) -> bool:
        now = time.time()
        if self._db is not None:
            try:
                res = await self._db.payments.update_one(
                    {"pay_ref": pay_ref, "status": "pending"},
                    {"$set": {"status": "paid", "payment_id": payment_id, "paid_at": now}},
                )
                if res.modified_count == 0:
                    return False
                if pay_ref in self._payments_mem:
                    self._payments_mem[pay_ref].update({"status": "paid", "payment_id": payment_id, "paid_at": now})
                return True
            except Exception as exc:
                logger.warning("claim_payment_record error: %s", exc)
                return False
        rec = self._payments_mem.get(pay_ref)
        if not rec or rec.get("status") != "pending":
            return False
        rec.update({"status": "paid", "payment_id": payment_id, "paid_at": now})
        return True

    async def cancel_payment_record(self, pay_ref: str) -> bool:
        if self._db is not None:
            try:
                res = await self._db.payments.update_one(
                    {"pay_ref": pay_ref, "status": "pending"},
                    {"$set": {"status": "cancelled", "cancelled_at": time.time()}},
                )
                if res.modified_count > 0:
                    if pay_ref in self._payments_mem:
                        self._payments_mem[pay_ref]["status"] = "cancelled"
                    return True
                return False
            except Exception as exc:
                logger.warning("cancel_payment_record error: %s", exc)
                return False
        rec = self._payments_mem.get(pay_ref)
        if not rec or rec.get("status") != "pending":
            return False
        rec["status"] = "cancelled"
        return True

    async def update_payment_metadata(self, pay_ref: str, updates: dict[str, Any]) -> None:
        if not updates:
            return
        rec = self._payments_mem.get(pay_ref)
        if rec is not None:
            meta = dict(rec.get("metadata") or {})
            meta.update(updates)
            rec["metadata"] = meta
        if self._db is not None:
            try:
                set_fields = {f"metadata.{k}": v for k, v in updates.items()}
                await self._db.payments.update_one({"pay_ref": pay_ref}, {"$set": set_fields})
            except Exception as exc:
                logger.debug("update_payment_metadata error: %s", exc)

    async def is_payment_id_already_fulfilled(self, payment_id: str, exclude_pay_ref: str = "") -> bool:
        if not payment_id:
            return False
        for ref, doc in self._payments_mem.items():
            if ref != exclude_pay_ref and doc.get("status") == "paid" and doc.get("payment_id") == payment_id:
                return True
        if self._db is not None:
            try:
                doc = await self._db.payments.find_one({
                    "payment_id": payment_id,
                    "status": "paid",
                    "pay_ref": {"$ne": exclude_pay_ref},
                })
                return bool(doc)
            except Exception as exc:
                logger.debug("is_payment_id_already_fulfilled error: %s", exc)
        return False

    async def get_expiring_premium_users(self, window_seconds: int = 86400) -> list[dict[str, Any]]:
        """Return premium users expiring within `window_seconds` who haven't been reminded for this expiry timestamp."""
        now = time.time()
        upper = now + max(3600, int(window_seconds))
        results: list[dict[str, Any]] = []
        if self._db is not None:
            try:
                cursor = self._db.users.find(
                    {
                        "is_premium": True,
                        "premium_until": {"$gt": now, "$lte": upper},
                    },
                    {"_id": 0},
                )
                async for doc in cursor:
                    until_val = float(doc.get("premium_until") or 0)
                    reminded_for = float(doc.get("expiry_reminded_for") or 0)
                    if until_val > 0 and abs(reminded_for - until_val) > 60:
                        results.append(doc)
                return results
            except Exception as exc:
                logger.debug("get_expiring_premium_users error: %s", exc)
        for doc in self._users_mem.values():
            if not doc.get("is_premium"):
                continue
            until_val = float(doc.get("premium_until") or 0)
            reminded_for = float(doc.get("expiry_reminded_for") or 0)
            if now < until_val <= upper and abs(reminded_for - until_val) > 60:
                results.append(doc)
        return results

    async def mark_expiry_reminded(self, user_id: int, premium_until: float) -> None:
        uid = int(user_id)
        until_val = float(premium_until or 0)
        if uid in self._users_mem:
            self._users_mem[uid]["expiry_reminded_for"] = until_val
        if self._db is not None:
            try:
                await self._db.users.update_one(
                    {"user_id": uid},
                    {"$set": {"expiry_reminded_for": until_val}},
                )
            except Exception as exc:
                logger.debug("mark_expiry_reminded error: %s", exc)
