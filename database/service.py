"""
High-Performance Asynchronous Data Access Layer (Service / DAO).
Bridges RAM in-memory caches with persistent MongoDB storage without introducing latency.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone, date
from typing import Any, Dict, Optional, Tuple
from .connection import MongoDBManager, get_db
from .models import (
    AuthorizedAdminModel,
    ChatSettingsModel,
    MentionScheduleModel,
    ModerationAuditLogModel,
    ProfileExemptionModel,
    ReportRecordModel,
    WarnIncident,
    migrate_chat_settings_document,
)


class DatabaseService:
    """
    Asynchronous Service layer managing data hydration, write-behind persistence,
    and schema migrations.
    """

    # --------------------------------------------------------------------------
    # 1. Cache Hydration (Bot Startup)
    # --------------------------------------------------------------------------
    @staticmethod
    async def hydrate_settings_cache(
        cache_dict: Dict[int, Dict[str, Any]],
        chat_titles_dict: Optional[Dict[int, str]] = None
    ) -> int:
        """
        Loads all group configurations from MongoDB into the bot's runtime memory cache.
        Guarantees 0ms read operations for incoming Telegram events.
        """
        db = get_db()
        if db is None:
            return 0

        count = 0
        try:
            # Low-memory projection: omit MongoDB internal _id field
            cursor = db.chat_settings.find({}, {"_id": 0})
            async for doc in cursor:
                chat_id = doc.get("chat_id")
                if not chat_id:
                    continue

                # Run progressive migration if schema version is older
                migrated_doc = migrate_chat_settings_document(doc)
                try:
                    model = ChatSettingsModel.model_validate(migrated_doc)
                    cache_dict[chat_id] = model.to_in_memory_dict()
                    if chat_titles_dict is not None and doc.get("chat_title"):
                        chat_titles_dict[chat_id] = str(doc["chat_title"])
                    count += 1
                except Exception as parse_err:
                    print(f"[DATABASE] Error parsing settings for chat {chat_id}: {parse_err}")

            print(f"[DATABASE] Hydrated {count} chat configurations into in-memory cache.")
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to hydrate settings from database: {e}")

        return count

    @staticmethod
    async def hydrate_chat_settings(
        chat_id: int,
        cache_dict: Dict[int, Dict[str, Any]],
        chat_titles_dict: Optional[Dict[int, str]] = None,
    ) -> bool:
        """Lazily loads a single group's configuration from MongoDB on cache miss."""
        db = get_db()
        if db is None:
            return False
        try:
            doc = await db.chat_settings.find_one({"chat_id": int(chat_id)}, {"_id": 0})
            if not doc:
                return False
            migrated_doc = migrate_chat_settings_document(doc)
            model = ChatSettingsModel.model_validate(migrated_doc)
            cache_dict[int(chat_id)] = model.to_in_memory_dict()
            if chat_titles_dict is not None and doc.get("chat_title"):
                chat_titles_dict[int(chat_id)] = str(doc["chat_title"])
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to hydrate settings for chat {chat_id}: {e}")
            return False

    @staticmethod
    def _to_epoch(val: Any) -> Optional[float]:
        """Converts datetime or ISO timestamp string safely to UTC epoch float."""
        if isinstance(val, datetime):
            dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        if isinstance(val, str):
            try:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                return None
        return None

    @staticmethod
    async def hydrate_warn_cache(
        warn_cache_dict: Dict[int, Dict[int, int]],
        warn_ts_dict: Optional[Dict[int, Dict[int, float]]] = None
    ) -> int:
        """
        Loads active user warning counters from MongoDB into the bot's runtime warn cache.
        Optionally populates warn_ts_dict with last_warned_at UTC epoch timestamps.
        """
        db = get_db()
        if db is None:
            return 0

        count = 0
        try:
            # Bandwidth & RAM optimized projection: load strictly active counters
            cursor = db.user_warnings.find(
                {"warn_count": {"$gt": 0}},
                {"_id": 0, "chat_id": 1, "user_id": 1, "warn_count": 1, "last_warned_at": 1}
            )
            async for doc in cursor:
                chat_id = doc.get("chat_id")
                user_id = doc.get("user_id")
                warn_count = int(doc.get("warn_count", 0))

                if chat_id and user_id and warn_count > 0:
                    warn_cache_dict[chat_id][user_id] = warn_count
                    if warn_ts_dict is not None:
                        ts = DatabaseService._to_epoch(doc.get("last_warned_at"))
                        if ts is not None:
                            warn_ts_dict[chat_id][user_id] = ts
                    count += 1

            print(f"[DATABASE] Hydrated {count} active user warnings into memory cache.")
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to hydrate warnings: {e}")

        return count

    @staticmethod
    async def get_user_warn_state(chat_id: int, user_id: int) -> Tuple[int, Optional[float]]:
        """
        Reads a single user's active warn count and last_warned_at epoch from MongoDB.
        Used strictly as a cache-miss safeguard so warnings never reset unexpectedly.
        """
        db = get_db()
        if db is None or not MongoDBManager.is_connected():
            return 0, None
        try:
            doc = await db.user_warnings.find_one(
                {"chat_id": chat_id, "user_id": user_id},
                {"_id": 0, "warn_count": 1, "last_warned_at": 1}
            )
            if not doc:
                return 0, None
            cnt = max(0, int(doc.get("warn_count", 0)))
            ts = DatabaseService._to_epoch(doc.get("last_warned_at"))
            return cnt, ts
        except Exception:
            return 0, None

    # --------------------------------------------------------------------------
    # 2. Write-Behind Persistence (Chat Settings)
    # --------------------------------------------------------------------------
    @classmethod
    def save_settings_background(cls, chat_id: int, chat_title: str, mem_dict: Dict[str, Any]) -> None:
        """
        Schedules non-blocking async write to MongoDB.
        Executes in background so Telegram message handling is NOT delayed.
        """
        if not MongoDBManager.is_connected():
            return

        asyncio.create_task(cls._persist_settings_worker(chat_id, chat_title, mem_dict))

    @staticmethod
    async def _persist_settings_worker(chat_id: int, chat_title: str, mem_dict: Dict[str, Any]) -> None:
        db = get_db()
        if db is None:
            return

        try:
            model = ChatSettingsModel.from_in_memory_dict(chat_id, chat_title, mem_dict)
            model.metadata.updated_at = datetime.now(timezone.utc)
            doc = model.model_dump(mode="json")

            await db.chat_settings.update_one(
                {"chat_id": chat_id},
                {"$set": doc},
                upsert=True
            )
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to persist chat {chat_id} settings: {e}")

    @staticmethod
    async def update_media_rule_atomic(
        chat_id: int,
        chat_title: str,
        dot_updates: Dict[str, Any],
        mem_dict: Dict[str, Any],
    ) -> bool:
        """
        Atomically updates only the changed media_rules / duration fields in MongoDB via dot-notation $set.
        Returns True if persisted cleanly (or running in in-memory mode with no DB), False on DB write failure.
        """
        db = get_db()
        if db is None:
            return not MongoDBManager.is_connected()

        try:
            now_dt = datetime.now(timezone.utc)
            set_payload: Dict[str, Any] = {
                "metadata.updated_at": now_dt,
                "chat_title": str(chat_title or f"Chat {chat_id}"),
            }
            for k, v in dot_updates.items():
                set_payload[f"media.{k}"] = v
                set_payload[f"custom_attributes.{k}"] = v

            res = await db.chat_settings.update_one(
                {"chat_id": int(chat_id)},
                {"$set": set_payload},
            )
            if getattr(res, "matched_count", 0) == 0:
                model = ChatSettingsModel.from_in_memory_dict(int(chat_id), chat_title, mem_dict)
                model.metadata.updated_at = now_dt
                doc = model.model_dump(mode="json")
                # Remove overlapping keys from $setOnInsert so a single atomic upsert never conflicts
                on_insert = {k: v for k, v in doc.items() if k not in ("metadata", "chat_title", "media", "custom_attributes")}
                await db.chat_settings.update_one(
                    {"chat_id": int(chat_id)},
                    {"$set": set_payload, "$setOnInsert": on_insert},
                    upsert=True,
                )
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Atomic media rule update failed for chat {chat_id}: {e}")
            return False

    # --------------------------------------------------------------------------
    # 3. Warnings Persistence
    # --------------------------------------------------------------------------
    @classmethod
    def record_warn_background(
        cls,
        chat_id: int,
        user_id: int,
        warned_by_id: int,
        reason: str,
        current_count: int
    ) -> None:
        """Schedules non-blocking warn recording in MongoDB."""
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls._record_warn_worker(chat_id, user_id, warned_by_id, reason, current_count))

    @staticmethod
    async def _record_warn_worker(
        chat_id: int,
        user_id: int,
        warned_by_id: int,
        reason: str,
        current_count: int
    ) -> None:
        db = get_db()
        if db is None:
            return

        try:
            incident = WarnIncident(
                reason=reason,
                warned_by_id=warned_by_id,
                warned_at=datetime.now(timezone.utc)
            ).model_dump(mode="json")

            now = datetime.now(timezone.utc)
            await db.user_warnings.update_one(
                {"chat_id": chat_id, "user_id": user_id},
                {
                    "$set": {
                        "warn_count": current_count,
                        "last_warned_at": now,
                        "updated_at": now,
                    },
                    "$push": {
                        "incidents": {
                            "$each": [incident],
                            "$slice": -20
                        }
                    }
                },
                upsert=True
            )
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to record warn: {e}")

    @classmethod
    def reset_warn_background(cls, chat_id: int, user_id: int) -> None:
        """Schedules warning reset in MongoDB."""
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls._reset_warn_worker(chat_id, user_id))

    @staticmethod
    async def _reset_warn_worker(chat_id: int, user_id: int) -> None:
        db = get_db()
        if db is None:
            return

        try:
            await db.user_warnings.update_one(
                {"chat_id": chat_id, "user_id": user_id},
                {"$set": {"warn_count": 0, "updated_at": datetime.now(timezone.utc)}}
            )
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to reset warn: {e}")

    @classmethod
    def cancel_warn_background(cls, chat_id: int, user_id: int, new_count: int) -> None:
        """Schedules warning decrement / cancellation in MongoDB."""
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls._cancel_warn_worker(chat_id, user_id, new_count))

    @staticmethod
    async def _cancel_warn_worker(chat_id: int, user_id: int, new_count: int) -> None:
        db = get_db()
        if db is None:
            return

        try:
            await db.user_warnings.update_one(
                {"chat_id": chat_id, "user_id": user_id},
                {
                    "$set": {"warn_count": max(0, new_count), "updated_at": datetime.now(timezone.utc)},
                    "$pop": {"incidents": 1}
                }
            )
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to cancel warn: {e}")

    # --------------------------------------------------------------------------
    # 4. Moderation Audit Trail
    # --------------------------------------------------------------------------
    @classmethod
    def log_moderation_background(
        cls,
        chat_id: int,
        admin_id: int,
        target_id: Optional[int],
        action: str,
        reason: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        """Non-blocking background logging for administrative actions."""
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls._log_moderation_worker(chat_id, admin_id, target_id, action, reason, metadata))

    @staticmethod
    async def _log_moderation_worker(
        chat_id: int,
        admin_id: int,
        target_id: Optional[int],
        action: str,
        reason: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        db = get_db()
        if db is None:
            return

        try:
            log_entry = ModerationAuditLogModel(
                chat_id=chat_id,
                admin_id=admin_id,
                target_id=target_id,
                action=action,
                reason=reason,
                metadata=metadata or {},
                timestamp=datetime.now(timezone.utc)
            ).model_dump(mode="json")

            await db.moderation_audit_logs.insert_one(log_entry)
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to log audit trail: {e}")

    # --------------------------------------------------------------------------
    # 5. Incident & Report Tracking
    # --------------------------------------------------------------------------
    @classmethod
    def record_report_background(
        cls,
        report_id: str,
        chat_id: int,
        target_user_id: int,
        reporter_user_id: int,
        message_id: int,
        message_snippet: str,
        reason: str
    ) -> None:
        """Records incoming member report in database."""
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(
            cls._record_report_worker(
                report_id, chat_id, target_user_id, reporter_user_id, message_id, message_snippet, reason
            )
        )

    @staticmethod
    async def _record_report_worker(
        report_id: str,
        chat_id: int,
        target_user_id: int,
        reporter_user_id: int,
        message_id: int,
        message_snippet: str,
        reason: str
    ) -> None:
        db = get_db()
        if db is None:
            return

        try:
            report_doc = ReportRecordModel(
                report_id=report_id,
                chat_id=chat_id,
                target_user_id=target_user_id,
                reporter_user_id=reporter_user_id,
                message_id=message_id,
                message_snippet=message_snippet,
                reason=reason,
                status="pending",
                created_at=datetime.now(timezone.utc)
            ).model_dump(mode="json")

            await db.reports.insert_one(report_doc)
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to record report: {e}")

    @classmethod
    def resolve_report_background(
        cls,
        chat_id: int,
        message_id: int,
        resolved_by: int,
        action_taken: str
    ) -> None:
        """Updates report status upon admin resolution."""
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls._resolve_report_worker(chat_id, message_id, resolved_by, action_taken))

    @staticmethod
    async def _resolve_report_worker(
        chat_id: int,
        message_id: int,
        resolved_by: int,
        action_taken: str
    ) -> None:
        db = get_db()
        if db is None:
            return

        try:
            now = datetime.now(timezone.utc)
            await db.reports.update_one(
                {"chat_id": chat_id, "message_id": message_id, "status": "pending"},
                {
                    "$set": {
                        "status": "resolved" if action_taken != "dismissed" else "dismissed",
                        "resolved_by": resolved_by,
                        "action_taken": action_taken,
                        "resolved_at": now,
                    }
                }
            )
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to resolve report in database: {e}")

    # --------------------------------------------------------------------------
    # 6. Global Accepted Members Entity & Broadcast DAL
    # --------------------------------------------------------------------------
    @classmethod
    def record_accepted_member_background(
        cls,
        user_id: int,
        first_name: str,
        last_name: Optional[str],
        username: Optional[str],
        full_name: str,
        chat_id: int,
        chat_title: str,
        bio: Optional[str] = None
    ) -> None:
        """Schedules non-blocking async persistence of accepted member into global entity."""
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls._persist_accepted_member_worker(
            user_id, first_name, last_name, username, full_name, chat_id, chat_title, bio
        ))

    @staticmethod
    async def _persist_accepted_member_worker(
        user_id: int,
        first_name: str,
        last_name: Optional[str],
        username: Optional[str],
        full_name: str,
        chat_id: int,
        chat_title: str,
        bio: Optional[str] = None
    ) -> None:
        db = get_db()
        if db is None:
            return

        try:
            now = datetime.now(timezone.utc)
            await db.accepted_members.update_one(
                {"user_id": user_id},
                {
                    "$set": {
                        "user_id": user_id,
                        "first_name": first_name or "",
                        "last_name": last_name or None,
                        "username": username.lower() if username else None,
                        "full_name": full_name or first_name or f"User {user_id}",
                        "last_accepted_at": now,
                        "status": "active",
                        "bio": bio,
                    },
                    "$setOnInsert": {
                        "first_accepted_at": now,
                    },
                    "$addToSet": {
                        "chat_ids": chat_id,
                        "chat_titles": chat_title,
                    },
                    "$inc": {
                        "accept_count": 1,
                    }
                },
                upsert=True
            )
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to record accepted member {user_id}: {e}", flush=True)

    @staticmethod
    async def hydrate_accepted_members_cache(cache_dict: Dict[int, Dict[str, Any]]) -> int:
        """Loads all globally accepted members from MongoDB into local memory cache on startup."""
        db = get_db()
        if db is None:
            return 0

        count = 0
        try:
            cursor = db.accepted_members.find({}, {"_id": 0}).sort("last_accepted_at", -1).limit(10000)
            async for doc in cursor:
                uid = doc.get("user_id")
                if uid:
                    if isinstance(doc.get("last_accepted_at"), (datetime, date)):
                        doc["last_accepted_at"] = doc["last_accepted_at"].isoformat()
                    if isinstance(doc.get("first_accepted_at"), (datetime, date)):
                        doc["first_accepted_at"] = doc["first_accepted_at"].isoformat()
                    cache_dict[uid] = doc
                    count += 1
            print(f"[DATABASE] Hydrated {count} globally accepted members into memory cache.")
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to hydrate accepted members: {e}")
        return count

    @staticmethod
    async def get_accepted_members(chat_id: Optional[int] = None, limit: int = 1000) -> list[Dict[str, Any]]:
        """Retrieves accepted members list, optionally filtered by group chat ID."""
        db = get_db()
        if db is None:
            return []

        query = {}
        if chat_id is not None:
            query = {"chat_ids": chat_id}

        try:
            cursor = db.accepted_members.find(query, {"_id": 0}).sort("last_accepted_at", -1).limit(limit)
            raw_list = await cursor.to_list(length=limit)
            for doc in raw_list:
                if isinstance(doc.get("last_accepted_at"), (datetime, date)):
                    doc["last_accepted_at"] = doc["last_accepted_at"].isoformat()
                if isinstance(doc.get("first_accepted_at"), (datetime, date)):
                    doc["first_accepted_at"] = doc["first_accepted_at"].isoformat()
            return raw_list
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to fetch accepted members: {e}")
            return []

    @staticmethod
    async def get_accepted_members_count(chat_id: Optional[int] = None) -> int:
        """Returns total count of accepted members in global entity or specific group."""
        db = get_db()
        if db is None:
            return 0

        query = {}
        if chat_id is not None:
            query = {"chat_ids": chat_id}

        try:
            return await db.accepted_members.count_documents(query)
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to count accepted members: {e}")
            return 0

    # --------------------------------------------------------------------------
    # 7. Mention-All Persistent Scheduling DAL
    # --------------------------------------------------------------------------
    @staticmethod
    async def load_mention_schedules() -> Dict[int, Dict[str, Any]]:
        """Loads all persistent Mention-All schedules from MongoDB."""
        db = get_db()
        if db is None:
            return {}

        schedules: Dict[int, Dict[str, Any]] = {}
        try:
            cursor = db.mention_schedules.find({}, {"_id": 0})
            async for doc in cursor:
                cid = doc.get("chat_id")
                if cid:
                    try:
                        model = MentionScheduleModel.model_validate(doc)
                        dumped = model.model_dump()
                        schedules[int(cid)] = dumped
                    except Exception as parse_err:
                        print(f"[DATABASE] Skipping invalid mention schedule for {cid}: {parse_err}")
            print(f"[DATABASE] Loaded {len(schedules)} persistent Mention-All schedules.")
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to load mention schedules: {e}")
        return schedules

    @classmethod
    def save_mention_schedule_background(cls, schedule_dict: Dict[str, Any]) -> None:
        """Schedules non-blocking persistence of a Mention-All schedule."""
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.save_mention_schedule(schedule_dict))

    @staticmethod
    async def save_mention_schedule(schedule_dict: Dict[str, Any]) -> bool:
        """Persists a single Mention-All schedule document to MongoDB."""
        db = get_db()
        if db is None:
            return False
        try:
            model = MentionScheduleModel.model_validate(schedule_dict)
            model.updated_at = datetime.now(timezone.utc)
            payload = model.model_dump(mode="json")
            # Preserve native BSON datetimes for indexed queries while remaining JSON-safe
            if model.next_run_at is not None:
                payload["next_run_at"] = model.next_run_at
            if model.last_run_at is not None:
                payload["last_run_at"] = model.last_run_at
            payload["updated_at"] = model.updated_at

            await db.mention_schedules.update_one(
                {"chat_id": model.chat_id},
                {"$set": payload},
                upsert=True,
            )
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to save mention schedule: {e}")
            return False

    @classmethod
    def delete_mention_schedule_background(cls, chat_id: int) -> None:
        """Schedules non-blocking deletion of a group's Mention-All schedule."""
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.delete_mention_schedule(chat_id))

    @staticmethod
    async def delete_mention_schedule(chat_id: int) -> bool:
        """Deletes a group's Mention-All schedule from MongoDB."""
        db = get_db()
        if db is None:
            return False
        try:
            await db.mention_schedules.delete_one({"chat_id": chat_id})
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to delete mention schedule for {chat_id}: {e}")
            return False

    # --------------------------------------------------------------------------
    # 8. Group-Specific Profile Exemptions (/free, /free bio)
    # --------------------------------------------------------------------------
    @staticmethod
    async def hydrate_chat_profile_exemptions(
        chat_id: int,
        cache_dict: Dict[int, Dict[int, Dict[str, Any]]],
    ) -> int:
        """Loads all profile exemptions for a specific chat_id from MongoDB."""
        db = get_db()
        if db is None:
            return 0
        count = 0
        try:
            cid = int(chat_id)
            cursor = db.profile_exemptions.find({"chat_id": cid}, {"_id": 0})
            async for doc in cursor:
                uid = doc.get("user_id")
                if uid:
                    try:
                        model = ProfileExemptionModel.model_validate(doc)
                        if model.exempt_media or model.exempt_bio_links or model.exempt_connected_channel:
                            cache_dict.setdefault(cid, {})[int(uid)] = model.model_dump()
                            count += 1
                    except Exception:
                        pass
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to hydrate profile exemptions for chat {chat_id}: {e}")
        return count

    @staticmethod
    async def hydrate_profile_exemptions(cache_dict: Dict[int, Dict[int, Dict[str, Any]]]) -> int:
        """Loads all per-group profile exemptions from MongoDB into memory cache on startup."""
        db = get_db()
        if db is None:
            return 0
        count = 0
        try:
            cursor = db.profile_exemptions.find({}, {"_id": 0})
            async for doc in cursor:
                cid = doc.get("chat_id")
                uid = doc.get("user_id")
                if cid and uid:
                    try:
                        model = ProfileExemptionModel.model_validate(doc)
                        if model.exempt_media or model.exempt_bio_links or model.exempt_connected_channel:
                            cache_dict.setdefault(int(cid), {})[int(uid)] = model.model_dump()
                            count += 1
                    except Exception as parse_err:
                        print(f"[DATABASE] Invalid profile exemption ({cid}, {uid}): {parse_err}")
            print(f"[DATABASE] Hydrated {count} group profile exemption record(s).")
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to hydrate profile exemptions: {e}")
        return count

    @staticmethod
    async def get_profile_exemption(chat_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        """Fetches a single profile exemption record directly from MongoDB on cache miss."""
        db = get_db()
        if db is None:
            return None
        try:
            doc = await db.profile_exemptions.find_one(
                {"chat_id": int(chat_id), "user_id": int(user_id)},
                {"_id": 0},
            )
            if not doc:
                return None
            return ProfileExemptionModel.model_validate(doc).model_dump()
        except Exception:
            return None

    @classmethod
    def upsert_profile_exemption_background(cls, record: Dict[str, Any]) -> None:
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.upsert_profile_exemption(record))

    @staticmethod
    async def upsert_profile_exemption(record: Dict[str, Any]) -> bool:
        """Atomically upserts or deletes a profile exemption record in MongoDB."""
        db = get_db()
        if db is None:
            return False
        try:
            model = ProfileExemptionModel.model_validate(record)
            if not model.exempt_media and not model.exempt_bio_links and not model.exempt_connected_channel:
                await db.profile_exemptions.delete_one({"chat_id": model.chat_id, "user_id": model.user_id})
                return True
            now = datetime.now(timezone.utc)
            await db.profile_exemptions.update_one(
                {"chat_id": model.chat_id, "user_id": model.user_id},
                {
                    "$set": {
                        "chat_id": model.chat_id,
                        "user_id": model.user_id,
                        "exempt_media": model.exempt_media,
                        "exempt_bio_links": model.exempt_bio_links,
                        "exempt_connected_channel": model.exempt_connected_channel,
                        "user_name": model.user_name,
                        "username": model.username,
                        "granted_by": model.granted_by,
                        "updated_at": now,
                    },
                    "$setOnInsert": {
                        "created_at": model.created_at or now,
                    },
                },
                upsert=True,
            )
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to upsert profile exemption: {e}")
            return False

    @classmethod
    def delete_profile_exemption_background(cls, chat_id: int, user_id: int) -> None:
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.delete_profile_exemption(chat_id, user_id))

    @staticmethod
    async def delete_profile_exemption(chat_id: int, user_id: int) -> bool:
        db = get_db()
        if db is None:
            return False
        try:
            await db.profile_exemptions.delete_one({"chat_id": int(chat_id), "user_id": int(user_id)})
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to delete profile exemption ({chat_id}, {user_id}): {e}")
            return False

    # --------------------------------------------------------------------------
    # 9. Group-Specific Authorized Administrators (/addadmin, /remadmin)
    # --------------------------------------------------------------------------
    @staticmethod
    async def hydrate_authorized_admins(cache_dict: Dict[int, Dict[int, Dict[str, Any]]]) -> int:
        """Loads all per-group authorized administrators from MongoDB into memory cache on startup."""
        db = get_db()
        if db is None:
            return 0
        count = 0
        try:
            cursor = db.authorized_admins.find({}, {"_id": 0})
            async for doc in cursor:
                cid = doc.get("chat_id")
                uid = doc.get("user_id")
                if cid and uid:
                    try:
                        model = AuthorizedAdminModel.model_validate(doc)
                        cache_dict.setdefault(int(cid), {})[int(uid)] = model.model_dump()
                        count += 1
                    except Exception as parse_err:
                        print(f"[DATABASE] Invalid authorized admin ({cid}, {uid}): {parse_err}")
            print(f"[DATABASE] Hydrated {count} group authorized administrator record(s).")
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to hydrate authorized admins: {e}")
        return count

    @staticmethod
    async def get_authorized_admin(chat_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        db = get_db()
        if db is None:
            return None
        try:
            doc = await db.authorized_admins.find_one(
                {"chat_id": int(chat_id), "user_id": int(user_id)},
                {"_id": 0},
            )
            if not doc:
                return None
            return AuthorizedAdminModel.model_validate(doc).model_dump()
        except Exception:
            return None

    @classmethod
    def upsert_authorized_admin_background(cls, record: Dict[str, Any]) -> None:
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.upsert_authorized_admin(record))

    @staticmethod
    async def upsert_authorized_admin(record: Dict[str, Any]) -> bool:
        """Atomically upserts a group-specific authorized administrator record without duplicates."""
        db = get_db()
        if db is None:
            return False
        try:
            model = AuthorizedAdminModel.model_validate(record)
            now = datetime.now(timezone.utc)
            await db.authorized_admins.update_one(
                {"chat_id": model.chat_id, "user_id": model.user_id},
                {
                    "$set": {
                        "chat_id": model.chat_id,
                        "user_id": model.user_id,
                        "can_delegate": model.can_delegate,
                        "user_name": model.user_name,
                        "username": model.username,
                        "granted_by": model.granted_by,
                        "updated_at": now,
                    },
                    "$setOnInsert": {
                        "created_at": model.created_at or now,
                    },
                },
                upsert=True,
            )
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to upsert authorized admin: {e}")
            return False

    @classmethod
    def delete_authorized_admin_background(cls, chat_id: int, user_id: int) -> None:
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.delete_authorized_admin(chat_id, user_id))

    @staticmethod
    async def delete_authorized_admin(chat_id: int, user_id: int) -> bool:
        db = get_db()
        if db is None:
            return False
        try:
            await db.authorized_admins.delete_one({"chat_id": int(chat_id), "user_id": int(user_id)})
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to delete authorized admin ({chat_id}, {user_id}): {e}")
            return False

    # --------------------------------------------------------------------------
    # 10. Advanced Message Scheduler (Schedules, Execution States, Execution Logs)
    # --------------------------------------------------------------------------
    @staticmethod
    async def load_all_message_schedules() -> list:
        db = get_db()
        if db is None:
            return []
        docs = []
        try:
            async for doc in db.message_schedules.find({}, {"_id": 0}):
                docs.append(doc)
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to load message schedules: {e}")
        return docs

    @staticmethod
    async def upsert_message_schedule(sched_dict: Dict[str, Any]) -> bool:
        db = get_db()
        if db is None:
            return False
        try:
            payload = dict(sched_dict)
            payload["updated_at"] = datetime.now(timezone.utc)
            await db.message_schedules.update_one(
                {"schedule_id": payload["schedule_id"]},
                {"$set": payload},
                upsert=True,
            )
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to upsert message schedule {sched_dict.get('schedule_id')}: {e}")
            return False

    @classmethod
    def upsert_message_schedule_background(cls, sched_dict: Dict[str, Any]) -> None:
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.upsert_message_schedule(sched_dict))

    @staticmethod
    async def delete_message_schedule(schedule_id: str) -> bool:
        db = get_db()
        if db is None:
            return False
        try:
            await db.message_schedules.delete_one({"schedule_id": str(schedule_id)})
            await db.schedule_states.delete_many({"schedule_id": str(schedule_id)})
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to delete message schedule {schedule_id}: {e}")
            return False

    @staticmethod
    async def load_all_schedule_states() -> list:
        db = get_db()
        if db is None:
            return []
        docs = []
        try:
            async for doc in db.schedule_states.find({}, {"_id": 0}):
                docs.append(doc)
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to load schedule states: {e}")
        return docs

    @staticmethod
    async def upsert_schedule_state(state_dict: Dict[str, Any]) -> bool:
        db = get_db()
        if db is None:
            return False
        try:
            payload = dict(state_dict)
            await db.schedule_states.update_one(
                {"schedule_id": payload["schedule_id"], "chat_id": int(payload["chat_id"])},
                {"$set": payload},
                upsert=True,
            )
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to upsert schedule state: {e}")
            return False

    @classmethod
    def upsert_schedule_state_background(cls, state_dict: Dict[str, Any]) -> None:
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.upsert_schedule_state(state_dict))

    @staticmethod
    async def claim_schedule_state_lock(
        schedule_id: str,
        chat_id: int,
        owner: str,
        now_dt: datetime,
        expires_at: datetime,
    ) -> bool:
        """
        Atomic distributed lock claim for multi-worker safety & abandoned-lock recovery.
        Returns True if this worker owns the lease, or True in pure in-memory mode.
        """
        db = get_db()
        if db is None:
            return True
        try:
            res = await db.schedule_states.update_one(
                {
                    "schedule_id": str(schedule_id),
                    "chat_id": int(chat_id),
                    "$or": [
                        {"lock_owner": None},
                        {"lock_owner": {"$exists": False}},
                        {"lock_expires_at": None},
                        {"lock_expires_at": {"$lt": now_dt}},
                        {"lock_owner": owner},
                    ],
                },
                {
                    "$set": {"lock_owner": owner, "lock_expires_at": expires_at},
                    "$setOnInsert": {"prev_message_ids": [], "retry_count": 0, "status": "idle"},
                },
                upsert=True,
            )
            return bool(res.matched_count or res.upserted_id or res.modified_count)
        except Exception as e:
            # E11000 DuplicateKeyError happens when peer worker holds active non-expired lease
            err_code = getattr(e, "code", None)
            if err_code == 11000 or "duplicate key" in str(e).lower():
                return False
            print(f"[DATABASE ERROR] Failed to claim schedule lock ({schedule_id}, {chat_id}): {e}")
            return False

    @staticmethod
    async def insert_schedule_log(log_dict: Dict[str, Any]) -> bool:
        db = get_db()
        if db is None:
            return False
        try:
            await db.schedule_logs.insert_one(dict(log_dict))
            return True
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to insert schedule log: {e}")
            return False

    @classmethod
    def insert_schedule_log_background(cls, log_dict: Dict[str, Any]) -> None:
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.insert_schedule_log(log_dict))

    @staticmethod
    async def query_schedule_logs(
        schedule_id: Optional[str] = None,
        chat_id: Optional[int] = None,
        limit: int = 50,
    ) -> list:
        db = get_db()
        if db is None:
            return []
        q: Dict[str, Any] = {}
        if schedule_id:
            q["schedule_id"] = str(schedule_id)
        if chat_id is not None:
            q["chat_id"] = int(chat_id)
        rows = []
        try:
            cursor = db.schedule_logs.find(q, {"_id": 0}).sort("executed_at", -1).limit(max(1, min(200, int(limit))))
            async for doc in cursor:
                rows.append(doc)
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to query schedule logs: {e}")
        return rows

    # --------------------------------------------------------------------------
    # 11. Inactive Group Activity Tracking & Full Group Data Purge
    # --------------------------------------------------------------------------
    @staticmethod
    async def touch_chat_activity(chat_id: int, chat_title: Optional[str], activity_ts: float) -> bool:
        db = get_db()
        if db is None:
            return False
        try:
            now_dt = datetime.fromtimestamp(float(activity_ts), tz=timezone.utc)
            upd: Dict[str, Any] = {
                "last_activity_at": float(activity_ts),
                "metadata.last_active_at": now_dt,
            }
            if chat_title:
                upd["chat_title"] = str(chat_title)
            res = await db.chat_settings.update_one({"chat_id": int(chat_id)}, {"$set": upd})
            return bool(res.matched_count)
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to update activity for chat {chat_id}: {e}")
            return False

    @classmethod
    def touch_chat_activity_background(cls, chat_id: int, chat_title: Optional[str], activity_ts: float) -> None:
        if not MongoDBManager.is_connected():
            return
        asyncio.create_task(cls.touch_chat_activity(chat_id, chat_title, activity_ts))

    @staticmethod
    async def purge_group_data(chat_id: int, chat_title: Optional[str] = None) -> Dict[str, int]:
        """Completely removes all persistent data belonging to a left/inactive group across all collections."""
        db = get_db()
        cid = int(chat_id)
        summary: Dict[str, int] = {}
        if db is None:
            return summary
        try:
            targets = [
                ("chat_settings", db.chat_settings, {"chat_id": cid}),
                ("user_warnings", db.user_warnings, {"chat_id": cid}),
                ("moderation_audit_logs", db.moderation_audit_logs, {"chat_id": cid}),
                ("reports", db.reports, {"chat_id": cid}),
                ("mention_schedules", db.mention_schedules, {"chat_id": cid}),
                ("profile_exemptions", db.profile_exemptions, {"chat_id": cid}),
                ("authorized_admins", db.authorized_admins, {"chat_id": cid}),
                ("message_schedules", db.message_schedules, {"scope": "GROUP", "chat_id": cid}),
                ("schedule_states", db.schedule_states, {"chat_id": cid}),
                ("schedule_logs", db.schedule_logs, {"chat_id": cid}),
            ]
            for name, coll, flt in targets:
                res = await coll.delete_many(flt)
                summary[name] = int(getattr(res, "deleted_count", 0))

            # Clean global schedule references to this group
            await db.message_schedules.update_many(
                {"scope": "GLOBAL"},
                {"$pull": {"included_chat_ids": cid, "excluded_chat_ids": cid}},
            )

            # Remove group from accepted_members & delete members who belong to no remaining groups
            pull_spec: Dict[str, Any] = {"chat_ids": cid}
            if chat_title:
                pull_spec["chat_titles"] = str(chat_title)
            await db.accepted_members.update_many({"chat_ids": cid}, {"$pull": pull_spec})
            res_am = await db.accepted_members.delete_many({"chat_ids": {"$size": 0}})
            summary["accepted_members_deleted"] = int(getattr(res_am, "deleted_count", 0))
        except Exception as e:
            print(f"[DATABASE ERROR] Failed to purge data for chat {cid}: {e}")
        return summary
