"""
MongoDB Asynchronous Connection Manager.
Built on Motor (AsyncIOMotorClient) with connection pooling and automated index provisioning.
"""

from __future__ import annotations

import logging
import os
from typing import Optional
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
import pymongo

logger = logging.getLogger("DatabaseManager")


class MongoDBManager:
    """
    Singleton connection lifecycle manager for MongoDB.
    Supports graceful offline fallback, connection pooling, and automatic index creation.
    """
    _client: Optional[AsyncIOMotorClient] = None
    _db: Optional[AsyncIOMotorDatabase] = None
    _is_connected: bool = False

    @classmethod
    async def connect(cls, uri: Optional[str] = None, db_name: Optional[str] = None) -> bool:
        """
        Initializes asynchronous connection pool to MongoDB.
        """
        mongo_uri = uri or os.getenv("MONGO_URI", "").strip()
        database_name = db_name or os.getenv("MONGO_DB_NAME", "telegram_admin_bot").strip()

        if not mongo_uri:
            print("[DATABASE] No MONGO_URI configured. Running in pure local in-memory cache mode.")
            cls._is_connected = False
            return False

        try:
            print(f"[DATABASE] Connecting to MongoDB instance ({database_name})...")
            # Resource-optimized Motor client tailored for Render Free/Hobby tiers:
            # - minPoolSize=1 / maxPoolSize=3: minimizes idle connection sockets and heartbeat overhead
            # - compressors='zlib': compresses BSON payloads over the wire by ~70% to conserve outbound bandwidth
            # - maxIdleTimeMS=45000: cleans up idle TCP sockets automatically
            cls._client = AsyncIOMotorClient(
                mongo_uri,
                maxPoolSize=3,
                minPoolSize=1,
                maxIdleTimeMS=45000,
                serverSelectionTimeoutMS=6000,
                connectTimeoutMS=6000,
                compressors="zlib",
                zlibCompressionLevel=6,
            )
            # Verify connectivity via ping
            await cls._client.admin.command("ping")
            cls._db = cls._client[database_name]
            cls._is_connected = True
            print("[DATABASE] Connection established successfully with connection pooling active.")

            # Create essential production indexes
            await cls._provision_indexes()
            return True

        except Exception as e:
            print(f"[DATABASE WARNING] Could not connect to MongoDB: {e}")
            print("[DATABASE] Bot will continue operating in ultra-fast local in-memory cache mode.")
            cls._is_connected = False
            cls._client = None
            cls._db = None
            return False

    @classmethod
    async def _provision_indexes(cls) -> None:
        """
        Idempotently provisions compound, unique, and query-optimized indexes.
        """
        if not cls._is_connected or cls._db is None:
            return

        try:
            # 1. Chat Settings: Primary unique lookup by chat_id
            await cls._db.chat_settings.create_index(
                [("chat_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_chat_settings_chat_id_unique"
            )

            # 2. User Warnings: Compound unique index on (chat_id, user_id)
            await cls._db.user_warnings.create_index(
                [("chat_id", pymongo.ASCENDING), ("user_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_user_warnings_chat_user_unique"
            )

            # 3. Moderation Audit Logs: Compound index + Auto-expiring TTL index (30 days) to prevent MongoDB storage exhaustion
            await cls._db.moderation_audit_logs.create_index(
                [("chat_id", pymongo.ASCENDING), ("timestamp", pymongo.DESCENDING)],
                name="idx_audit_logs_chat_time"
            )
            await cls._db.moderation_audit_logs.create_index(
                [("timestamp", pymongo.ASCENDING)],
                expireAfterSeconds=2592000,
                name="idx_audit_logs_ttl_30d"
            )

            # 4. Reports: Query index for pending/resolved reports + Auto-expiring TTL index (60 days)
            await cls._db.reports.create_index(
                [("chat_id", pymongo.ASCENDING), ("status", pymongo.ASCENDING)],
                name="idx_reports_chat_status"
            )
            await cls._db.reports.create_index(
                [("report_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_reports_id_unique"
            )
            await cls._db.reports.create_index(
                [("created_at", pymongo.ASCENDING)],
                expireAfterSeconds=5184000,
                name="idx_reports_ttl_60d"
            )

            # 5. Accepted Members: Global unified entity for cross-group member auditing and broadcasts
            await cls._db.accepted_members.create_index(
                [("user_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_accepted_members_user_id_unique"
            )
            await cls._db.accepted_members.create_index(
                [("chat_ids", pymongo.ASCENDING)],
                name="idx_accepted_members_chat_ids"
            )
            await cls._db.accepted_members.create_index(
                [("last_accepted_at", pymongo.DESCENDING)],
                name="idx_accepted_members_last_accepted"
            )

            # 6. Mention-All Schedules: Persistent automated group schedules
            await cls._db.mention_schedules.create_index(
                [("chat_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_mention_schedules_chat_id_unique"
            )
            await cls._db.mention_schedules.create_index(
                [("enabled", pymongo.ASCENDING), ("next_run_at", pymongo.ASCENDING)],
                name="idx_mention_schedules_enabled_next"
            )

            # 7. Group-Specific Profile Exemptions (/free, /freebio, /freechannel)
            await cls._db.profile_exemptions.create_index(
                [("chat_id", pymongo.ASCENDING), ("user_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_profile_exemptions_chat_user_unique"
            )

            # 8. Group-Specific Authorized Administrators (/addadmin, /remadmin)
            await cls._db.authorized_admins.create_index(
                [("chat_id", pymongo.ASCENDING), ("user_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_authorized_admins_chat_user_unique"
            )

            # 9. Advanced Message Scheduler (Schedules, Per-Group States, TTL Execution Logs)
            await cls._db.message_schedules.create_index(
                [("schedule_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_msg_schedules_id_unique"
            )
            await cls._db.message_schedules.create_index(
                [("scope", pymongo.ASCENDING), ("chat_id", pymongo.ASCENDING), ("active", pymongo.ASCENDING)],
                name="idx_msg_schedules_scope_chat_active"
            )
            await cls._db.schedule_states.create_index(
                [("schedule_id", pymongo.ASCENDING), ("chat_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_sched_states_sched_chat_unique"
            )
            await cls._db.schedule_states.create_index(
                [("status", pymongo.ASCENDING), ("next_execution_at", pymongo.ASCENDING)],
                name="idx_sched_states_status_next"
            )
            await cls._db.schedule_logs.create_index(
                [("schedule_id", pymongo.ASCENDING), ("chat_id", pymongo.ASCENDING), ("executed_at", pymongo.DESCENDING)],
                name="idx_sched_logs_sched_chat_time"
            )
            await cls._db.schedule_logs.create_index(
                [("executed_at", pymongo.ASCENDING)],
                expireAfterSeconds=2592000,
                name="idx_sched_logs_ttl_30d"
            )

            print("[DATABASE] Production database indexes successfully provisioned.")
        except Exception as e:
            print(f"[DATABASE] Index creation notice: {e}")

    @classmethod
    async def disconnect(cls) -> None:
        """Closes the client connection pool gracefully."""
        if cls._client:
            cls._client.close()
            cls._is_connected = False
            print("[DATABASE] MongoDB client connection pool closed cleanly.")

    @classmethod
    def get_database(cls) -> Optional[AsyncIOMotorDatabase]:
        """Returns the active Motor database instance or None."""
        return cls._db

    @classmethod
    def is_connected(cls) -> bool:
        """Checks if active MongoDB connection is verified."""
        return cls._is_connected


def get_db() -> Optional[AsyncIOMotorDatabase]:
    """Helper shortcut to access the MongoDB database handle."""
    return MongoDBManager.get_database()
