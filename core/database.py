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

    async def upsert_user(self, user_id: int, first_name: str = "", username: str | None = None) -> None:
        uid = int(user_id)
        now = time.time()
        doc = {
            "user_id": uid,
            "first_name": first_name or "",
            "username": username or "",
            "last_seen": now,
        }
        self._users_mem[uid] = doc
        if self._db is None:
            return
        try:
            await self._db.users.update_one(
                {"user_id": uid},
                {"$set": doc, "$setOnInsert": {"joined_at": now}},
                upsert=True,
            )
        except Exception as exc:
            logger.debug("upsert_user error: %s", exc)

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
