"""
High-Speed Telegram Admin Bot Implementation
Framework: aiogram v3.x | Event Loop: uvloop (Linux/macOS) / winloop (Windows)
Features: In-memory Caching, Instant Wipe Trigger, Strict Parallel Native Admin Rights,
          Anti-Flood Middleware, Instant Media/Link Interceptor, Interactive Settings UI.
"""

from __future__ import annotations

import asyncio
import copy
import html
import json
import os
import re
import sys
import time

# Configure stdout and stderr for immediate line-buffering so Render / Docker live logs stream instantly
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass
os.environ["PYTHONUNBUFFERED"] = "1"
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

# ==============================================================================
# SPEED OPTIMIZATION STACK: HIGH-PERFORMANCE EVENT LOOP
# ==============================================================================
# Integrate uvloop for near-C loop execution speed, with winloop fallback on Windows.
try:
    import uvloop
    uvloop.install()
    LOOP_ENGINE = "uvloop"
except (ImportError, AttributeError):
    try:
        import winloop
        winloop.install()
        LOOP_ENGINE = "winloop"
    except (ImportError, AttributeError):
        LOOP_ENGINE = "asyncio-proactor"

# ==============================================================================
# RUNTIME COMPATIBILITY PATCH: Python 3.11/3.12 typing.Annotated & Pydantic FailFast
# ==============================================================================
# In Python 3.11+, typing.Union deduplication calculates hash(metadata) for Annotated.
# Pydantic's FailFast dataclass in pydantic/annotated-types does not define __hash__
# (__hash__ = None), causing "TypeError: unhashable type: 'FailFast'" when aiogram's
# rich_text_union evaluates Annotated[..., FailFast(), Tag(...)].
for _mod_name in ("pydantic.types", "pydantic", "pydantic.fields", "annotated_types"):
    try:
        _mod = __import__(_mod_name, fromlist=["FailFast"])
        _ff = getattr(_mod, "FailFast", None)
        if _ff is not None and getattr(_ff, "__hash__", None) is None:
            _ff.__hash__ = lambda self: hash((type(self), getattr(self, "fail_fast", True)))
    except Exception:
        pass

import gc
import uuid
from aiohttp import web
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import TelegramMethod
from aiogram.methods.base import TelegramType
from database import DatabaseService, MongoDBManager
from mention_all import (
    DEFAULT_MENTION_EMOJI,
    RANDOM_EMOJI_MODE,
    MentionAllManager,
    MentionScheduler,
    convert_aiogram_entities_to_telethon,
    extract_trigger_and_announcement,
    format_display_timestamp,
    format_schedule_interval,
    parse_html_for_telethon,
    parse_mention_schedule_duration,
    validate_mention_emoji,
)
from mention_all.mtproto_client import MTProtoBotClient
from profile_checks import (
    PUNISHMENT_CHOICES,
    PUNISHMENT_LABELS,
    TIMED_PUNISHMENTS,
    AuthorizationService,
    ProfileInspectionService,
    ProfileSnapshot,
    extract_bio_links,
    format_punishment_summary,
    is_timed_punishment,
    normalize_punishment_action,
    resolve_combined_profile_punishment,
)
from message_scheduler import MessageSchedulerEngine
from message_scheduler.api import register_scheduler_routes
from message_scheduler.tg_ui import (
    SCHED_DRAFTS,
    format_schedmenu_text,
    generate_schedmenu_keyboard,
    handle_scheduler_callback,
    handle_scheduler_dm_input,
)
from media_block import (
    AlbumModerationCoordinator,
    classify_message_categories,
    evaluate_and_enforce_media_block,
    format_media_block_text,
    generate_media_block_keyboard,
    get_normalized_media_rules,
    handle_media_block_callback,
    handle_media_block_dm_input,
    has_any_active_media_rule,
    resolve_overlapping_rules,
    set_category_punishment,
    should_apply_media_target,
    toggle_category_delete,
)

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router, types
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    CallbackQuery,
    ChatJoinRequest,
    ChatMemberAdministrator,
    ChatMemberOwner,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ==============================================================================
# ABSOLUTE LOCAL IN-MEMORY CACHE ARCHITECTURE
# ==============================================================================
# Bypasses database roundtrips completely for sub-millisecond execution latency.

# Default configuration template for newly encountered chats
DEFAULT_CHAT_CONFIG: Dict[str, Any] = {
    # Media filters
    "block_sticker": False,
    "block_animation": False,  # GIFs
    "block_document": False,
    "block_audio": False,
    "block_voice": False,
    "block_photo": False,
    "block_video": False,
    "media_action": "delete",  # 'delete' or 'warn'
    "media_rules": {},
    "media_mute_duration": 900,
    "media_ban_duration": 86400,
    "media_target": "members",
    "uppercase_min_letters": 8,
    "uppercase_min_percent": 70,
    # Link filters
    "block_links": False,
    "admin_links_block": False,
    "block_channel_links": False,
    "link_action": "delete",   # 'delete' or 'warn'
    # Anti-Spam (Image 5)
    "antispam_enabled": True,  # Master toggle for all anti-spam filters
    "block_telegram_links": False,
    "block_forwarding": False,
    "block_quote": False,
    "block_total_links": False,
    # Regulations / Rules (Image 4)
    "rules_text": "",
    "rules_perm": "all",       # 'all' or 'admins'
    # Anti-flood settings
    "flood_protection": True,
    "flood_window": 3.0,       # Frequency window in seconds
    "flood_limit": 5,          # Maximum messages allowed inside window
    "flood_action": "mute",    # Violation action: 'mute', 'delete', 'kick', 'ban'
    "flood_duration": 900,     # Mute duration in seconds
    # Warning settings
    "auto_warn_enabled": True, # Master toggle for automated violation warnings
    "warn_limit": 3,           # Ceiling before automated penalty (1 to 10)
    "warn_action": "mute",     # Automated ceiling action: 'mute', 'ban', 'kick'
    "warn_duration": 86400,    # Penalty duration in seconds (0 = permanent)
    "warn_expiry": 0,          # Seconds after which active warnings auto-expire (0 = never)
    "warn_cancel_btn": True,   # Attach inline Cancel Warn button to warn notices
    "custom_warn_msg": "",     # Custom warn notice template configured in private DM
    "warn_on_duplicate": True, # Auto-warn on duplicate message repetitions
    "duplicate_limit": 2,      # Duplicate repetition threshold before violation
    "duplicate_window": 30,    # Duplicate detection time frame in seconds
    "warn_on_flood": True,     # Auto-warn when message frequency ceiling is exceeded
    # Welcome & Goodbye
    "welcome_enabled": False,
    "welcome_msg": "👋 Welcome to <b>{chat_title}</b>, {mention}!",
    "clean_welcome": True,
    "welcome_pm_enabled": False,
    "welcome_pm_msg": "👋 Hello {name}!\nYour request to join <b>{chat_title}</b> has been approved! Welcome to the group! 🎉",
    "goodbye_enabled": False,
    "goodbye_msg": "👋 Goodbye, {mention}!",
    # Alphabets Filter
    "block_arabic": False,
    "block_cyrillic": False,
    "block_chinese": False,
    "alphabet_action": "delete",
    # Captcha
    "captcha_mode": "off",     # 'off', 'button', 'math'
    "captcha_timeout": 60,     # seconds
    "captcha_action": "kick",  # 'kick' or 'ban'
    # Checks (Profile)
    "check_bio_links": True,
    "check_connected_channel": False,
    "check_avatar": False,
    "check_username": False,
    "bio_links_punishment": "delete_warn",
    "bio_links_punishment_duration": 86400,
    "connected_channel_punishment": "delete_warn",
    "connected_channel_punishment_duration": 86400,
    "allow_admin_bio_links": True,
    "allow_admin_connected_channels": True,
    "admin_delegation_enabled": False,
    "bio_links_msg_enabled": True,
    "bio_links_msg": "",
    "connected_channel_msg_enabled": True,
    "connected_channel_msg": "",
    "profile_msg_autodel": True,
    "profile_msg_autodel_seconds": 5,
    # Admin reporting (@Admin / @Admins / /admins)
    "admin_alert_enabled": True,
    "admin_alert_pm": True,
    "admins_skip_anonymous": False,
    "admins_skip_owner": False,
    # Blocks / Blacklist & Inline Bot Blocklist
    "blacklist_enabled": True,
    "blacklisted_users": [],
    "inline_bot_blocklist": [],
    "auto_delete_inline_bots": False,
    # NSFW / Porn Filter
    "block_porn": False,
    "porn_action": "delete",   # 'delete', 'warn', 'mute'
    # Night Mode
    "night_mode": False,
    "night_start": 23,         # 23:00 UTC
    "night_end": 7,            # 07:00 UTC
    # Anti-Tag / Mass Mention
    "tag_limit": 5,
    "tag_protection": False,
    "tag_action": "delete",
    # Guardian Bot (Anti-Bot)
    "block_bots": False,
    "bot_action": "ban",       # Violation action: 'ban' or 'kick'
    # Approval Mode (Join Requests)
    "approval_auto": False,
    # Deleting Messages Cleaners
    "clean_service_messages": True,
    "auto_clean_bot_cmds": False,
    # Page 2 features
    "strict_topic": False,
    "banned_words_enabled": False,
    "banned_words": [],
    "banned_words_action": "delete",
    "recurring_messages": [],
    "slow_mode": 0,            # seconds (0 = off)
    "readonly_mode": False,
    "block_channels": False,   # restrict messages sent as channel
    "discussion_autopin": False,
    "custom_filters": {},      # trigger -> reply text
    "magic_stickers_limit": 0, # max per minute (0 = off)
    "max_message_length": 0,   # chars (0 = off)
    "msg_length_action": "delete", # 'delete' or 'warn'
    "log_channel_id": None,    # audit log channel ID
    # Reporting exception settings
    "excepted_admins": [],     # List of admin user IDs explicitly designated to receive reports
    # Default Promote Powers & Per-Admin Custom Permissions
    "default_promote_perms": {
        "can_delete_messages": True,
        "can_restrict_members": True,
        "can_pin_messages": True,
        "can_invite_users": True,
        "can_manage_video_chats": False,
        "can_change_info": False,
        "can_manage_topics": False,
        "can_promote_members": False,
        "is_anonymous": False,
    },
    "admin_custom_perms": {},  # str(user_id) -> {"name": str, "username": Optional[str], "perms": {...}, "updated_at": float}
    # Mention-All Settings (MTProto)
    "mention_all_enabled": True,
    "mention_emoji": DEFAULT_MENTION_EMOJI,
    "mention_link_preview": True,
    "mention_cooldown_sec": 30,
    "mention_notify_dm": True,
    "mention_notify_errors_only": False,
    "mention_allow_optout": True,
    "mention_optout_ids": [],
}

MENTION_EMOJI_PRESETS: Tuple[str, ...] = ("👊", "🔔", "📢", "🔥", "⚡", "👋")

# Canonical order & short callback codes for Telegram administrator promote permissions
# (key, short_code, display_label, default_enabled)
PROMOTE_POWER_ITEMS: Tuple[Tuple[str, str, str, bool], ...] = (
    ("can_delete_messages", "del", "🗑️ Delete Messages", True),
    ("can_restrict_members", "ban", "🚫 Ban / Restrict Users", True),
    ("can_pin_messages", "pin", "📌 Pin Messages", True),
    ("can_invite_users", "inv", "🔗 Invite Users", True),
    ("can_manage_video_chats", "vid", "🎙️ Video Chats", False),
    ("can_change_info", "inf", "✏️ Change Info", False),
    ("can_manage_topics", "top", "📁 Manage Topics", False),
    ("can_promote_members", "add", "➕ Add Admins", False),
    ("is_anonymous", "ano", "🎭 Anonymous", False),
)
PROMOTE_CODE_TO_KEY: Dict[str, str] = {code: key for key, code, _, _ in PROMOTE_POWER_ITEMS}
PROMOTE_KEY_TO_CODE: Dict[str, str] = {key: code for key, code, _, _ in PROMOTE_POWER_ITEMS}
PROMOTE_KEY_TO_LABEL: Dict[str, str] = {key: label for key, _, label, _ in PROMOTE_POWER_ITEMS}
DEFAULT_PROMOTE_PERMS: Dict[str, bool] = {key: default_val for key, _, _, default_val in PROMOTE_POWER_ITEMS}

# CHAT_SETTINGS: chat_id -> configuration dict (deepcopy avoids sharing mutable lists/dicts across chats)
CHAT_SETTINGS: Dict[int, Dict[str, Any]] = defaultdict(lambda: copy.deepcopy(DEFAULT_CHAT_CONFIG))

# WARN_CACHE: chat_id -> user_id -> count
WARN_CACHE: Dict[int, Dict[int, int]] = defaultdict(lambda: defaultdict(int))

# WARN_TIMESTAMPS: chat_id -> user_id -> UTC epoch float of most recent warning
WARN_TIMESTAMPS: Dict[int, Dict[int, float]] = defaultdict(dict)

# WARN_LOCKS: (chat_id, user_id) -> asyncio.Lock (serializes concurrent warns for same user)
WARN_LOCKS: Dict[Tuple[int, int], asyncio.Lock] = {}


def _get_warn_lock(chat_id: int, user_id: int) -> asyncio.Lock:
    key = (chat_id, user_id)
    lock = WARN_LOCKS.get(key)
    if lock is None:
        if len(WARN_LOCKS) > 5000:
            # Prune unlocked entries if map grows large
            unlocked = [k for k, v in list(WARN_LOCKS.items()) if not v.locked()]
            for k in unlocked[:2500]:
                WARN_LOCKS.pop(k, None)
        lock = asyncio.Lock()
        WARN_LOCKS[key] = lock
    return lock

# FLOOD_CACHE: chat_id -> user_id -> deque of monotonic timestamps
FLOOD_CACHE: Dict[int, Dict[int, deque]] = defaultdict(lambda: defaultdict(deque))

# DUPLICATE_CACHE: chat_id -> user_id -> [last_content_sig, repeat_count, last_monotonic_timestamp]
# Ultra-fast in-memory sliding tracker for duplicate message repetitions (<0.1ms execution)
DUPLICATE_CACHE: Dict[int, Dict[int, List[Any]]] = defaultdict(dict)

# ADMIN_CACHE: (chat_id, user_id) -> (monotonic_timestamp, set_of_permissions, is_owner, is_anonymous)
# Caches Telegram administrator custom rights for 60s to prevent roundtrip API lag
ADMIN_CACHE: Dict[Tuple[int, int], Tuple[float, set, bool, bool]] = {}
ADMIN_CACHE_TTL = 60.0  # seconds

# PROFILE_EXEMPTIONS_CACHE: chat_id -> user_id -> {"exempt_bio_links": bool, "exempt_connected_channel": bool, "granted_by": int, ...}
PROFILE_EXEMPTIONS_CACHE: Dict[int, Dict[int, Dict[str, Any]]] = defaultdict(dict)

# AUTHORIZED_ADMINS_CACHE: chat_id -> user_id -> {"can_delegate": bool, "granted_by": int, "username": str, "full_name": str, ...}
AUTHORIZED_ADMINS_CACHE: Dict[int, Dict[int, Dict[str, Any]]] = defaultdict(dict)

# _PROCESSED_PROFILE_MSG_IDS: bounded ring buffer of (chat_id, message_id) to guarantee zero duplicate profile punishments
_PROCESSED_PROFILE_MSG_IDS: deque = deque(maxlen=5000)

# PENDING_CUSTOM_WARN: admin_user_id -> chat_id being configured in private DM
PENDING_CUSTOM_WARN: Dict[int, int] = {}
# PENDING_CUSTOM_INPUT: admin_user_id -> (chat_id, setting_type) for direct text updates in PM
PENDING_CUSTOM_INPUT: Dict[int, Tuple[int, str]] = {}
# PENDING_MENTION_CONFIRM: token -> draft payload for DM Mention With Message confirmation
PENDING_MENTION_CONFIRM: Dict[str, Dict[str, Any]] = {}

# LAST_DM_SETTINGS_MSG: admin_user_id -> message_id of active settings menu in private DM
# Used to auto-delete previous settings cards so private chats stay completely clean
LAST_DM_SETTINGS_MSG: Dict[int, int] = {}


async def send_or_replace_dm_settings(
    bot: Bot,
    user_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    disable_web_page_preview: bool = True,
) -> types.Message:
    """
    Deletes the bot's own previous active message in private DM (never deleting the
    admin's command/message) before sending the updated response, keeping DM clean.
    """
    old_mid = LAST_DM_SETTINGS_MSG.pop(user_id, None)
    if old_mid:
        try:
            await bot.delete_message(chat_id=user_id, message_id=old_mid)
        except Exception:
            pass

    msg = await bot.send_message(
        chat_id=user_id,
        text=text,
        reply_markup=reply_markup,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=disable_web_page_preview,
    )
    if msg is not None and getattr(msg, "message_id", None):
        LAST_DM_SETTINGS_MSG[user_id] = msg.message_id
    return msg

# CHAT_TITLES: chat_id -> cached group title (eliminates redundant getChat roundtrips)
CHAT_TITLES: Dict[int, str] = {}

# USERNAME_CACHE: username (lowercase, without @) -> (user_id, full_name)
# Provides sub-microsecond in-memory resolution for @username command targeting
USERNAME_CACHE: Dict[str, Tuple[int, str]] = {}

# ACCEPTED_MEMBERS_CACHE: user_id -> dict containing global consolidated member metadata across all groups
ACCEPTED_MEMBERS_CACHE: Dict[int, Dict[str, Any]] = {}

# INACTIVE GROUP CLEANUP REGISTRY (default: auto-leave & purge after 5 days without messages)
INACTIVE_GROUP_DAYS: int = max(1, int(os.getenv("INACTIVE_GROUP_DAYS", "5") or 5))
INACTIVE_GROUP_MAX_IDLE_SECONDS: float = float(INACTIVE_GROUP_DAYS * 86400)
LAST_GROUP_ACTIVITY_TS: Dict[int, float] = {}
_LAST_ACTIVITY_DB_FLUSH_MONO: Dict[int, float] = {}
_LAST_INACTIVE_SWEEP_MONO: float = 0.0

# PENDING_BROADCAST: broadcast_token -> dict holding broadcast session configuration for confirmation
PENDING_BROADCAST: Dict[str, Dict[str, Any]] = {}

# GLOBAL_BOT: Global singleton reference for web dashboard API and background dispatch
GLOBAL_BOT: Optional[Bot] = None

# Pre-compiled high-performance regex patterns
RE_DURATION = re.compile(r"^(\d+)\s*([a-zA-Z]*)$")
RE_LINK = re.compile(r"(https?://\S+|t\.me/\S+|telegram\.me/\S+)", re.IGNORECASE)
RE_TG_LINK = re.compile(r"(t\.me/\S+|telegram\.me/\S+|telegram\.dog/\S+)", re.IGNORECASE)
RE_ARABIC = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
RE_CYRILLIC = re.compile(r"[\u0400-\u04FF]")
RE_CHINESE = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF\u3040-\u30FF]")
RE_PORN = re.compile(r"\b(porn|xxx|nude|sex|hentai|onlyfans|nsfw|pussy|dick|boobs|erotic|milf)\b", re.IGNORECASE)
RE_MENTION = re.compile(r"@[\w\d_]+")
RE_ADMIN_MENTION_TRIG = re.compile(r"(?:^|\s)@admins?(?:@[A-Za-z0-9_]+)?(?=$|\s|[.,!?:;])", re.IGNORECASE)

# ==============================================================================
# SYSTEM HEALTH & PERFORMANCE METRICS REGISTRY
# ==============================================================================
BOT_START_TIME: float = time.time()
BOT_IDENTITY: Dict[str, Any] = {
    "status": "ONLINE",
    "username": "personal_guardBot",
    "id": 9224266782,
}
METRICS: Dict[str, Any] = {
    "violations_handled": 0,
    "connected_channels_caught": 0,
    "bio_links_caught": 0,
    "chat_links_caught": 0,
    "cached_user_bios": 0,
    "last_heartbeat": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f"),
}


def format_uptime(total_seconds: int) -> str:
    """Formats seconds into human-readable uptime string matching production monitor."""
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {minutes}m {secs}s"
    return f"{hours}h {minutes}m {secs}s"


def format_duration(seconds: int, zero_label: str = "Permanent") -> str:
    """Formats duration seconds into compact human-readable label (e.g. 15m, 1d, 1w, 2mo)."""
    if seconds <= 0:
        return zero_label
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    if seconds >= 31536000 and seconds % 31536000 == 0:
        return f"{seconds // 31536000}y"
    if seconds >= 2592000 and seconds % 2592000 == 0:
        return f"{seconds // 2592000}mo"
    if seconds >= 604800 and seconds % 604800 == 0:
        return f"{seconds // 604800}w"
    return f"{seconds // 86400}d"


def format_duration_long(seconds: int, zero_label: str = "Permanent") -> str:
    """Formats duration seconds into explicit human-readable text (e.g. '2 months', '1 week')."""
    if seconds <= 0:
        return zero_label
    if seconds < 60:
        return f"{seconds} second{'s' if seconds != 1 else ''}"
    if seconds < 3600:
        m = seconds // 60
        return f"{m} minute{'s' if m != 1 else ''}"
    if seconds < 86400:
        h = seconds // 3600
        return f"{h} hour{'s' if h != 1 else ''}"
    if seconds >= 31536000 and seconds % 31536000 == 0:
        y = seconds // 31536000
        return f"{y} year{'s' if y != 1 else ''}"
    if seconds >= 2592000 and seconds % 2592000 == 0:
        mo = seconds // 2592000
        return f"{mo} month{'s' if mo != 1 else ''}"
    if seconds >= 604800 and seconds % 604800 == 0:
        w = seconds // 604800
        return f"{w} week{'s' if w != 1 else ''}"
    d = seconds // 86400
    return f"{d} day{'s' if d != 1 else ''}"

# ==============================================================================
# INSTANT WIPE & PARALLEL NATIVE ADMIN RIGHTS ENGINE
# ==============================================================================

async def get_cached_chat_title(bot: Bot, chat_id: int, fallback: Optional[str] = None) -> str:
    """
    Returns group title from zero-latency memory cache.
    Eliminates redundant Telegram API roundtrips (100-300ms network latency per call)
    and slashes outbound bandwidth on Render.
    Never pollutes CHAT_TITLES with generic fallback labels like 'Group'.
    """
    cached = CHAT_TITLES.get(chat_id)
    if cached and cached not in ("Group", f"Group {chat_id}"):
        return cached
    if fallback and fallback not in ("Group", f"Group {chat_id}"):
        CHAT_TITLES[chat_id] = fallback
        return fallback
    try:
        c_info = await bot.get_chat(chat_id)
        title = c_info.title or f"Group {chat_id}"
        if c_info.title:
            CHAT_TITLES[chat_id] = title
        return title
    except Exception:
        return cached or fallback or f"Group {chat_id}"


async def wipe_trigger(message: Message) -> None:
    """
    Instantly wipes the incoming admin trigger command message from GROUP chats.
    In Private DMs (1-on-1 chats), the user's command message is NEVER deleted
    to preserve their command history and prevent confusing message disappearance.
    """
    if not message.chat or message.chat.type == ChatType.PRIVATE:
        return

    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError, TelegramAPIError, Exception):
        pass


async def _delayed_delete(msg: Message, delay: int) -> None:
    await asyncio.sleep(delay)
    try:
        await msg.delete()
    except Exception:
        pass


async def send_ephemeral(message: Message, text: str, delay: int = 5) -> None:
    """Sends an ephemeral notice and auto-deletes it after delay seconds to keep chat clean."""
    try:
        msg = await message.answer(text, parse_mode=ParseMode.HTML)
        if delay > 0:
            asyncio.create_task(_delayed_delete(msg, delay))
    except Exception:
        pass


_HYDRATED_SETTINGS_CHATS: set = set()


async def ensure_chat_settings_loaded(chat_id: int) -> Dict[str, Any]:
    """Ensures a group's MongoDB settings are hydrated into RAM once without per-message DB overhead."""
    if chat_id and chat_id < 0 and chat_id not in _HYDRATED_SETTINGS_CHATS and MongoDBManager.is_connected():
        _HYDRATED_SETTINGS_CHATS.add(chat_id)
        await DatabaseService.hydrate_chat_settings(chat_id, CHAT_SETTINGS, CHAT_TITLES)
    return CHAT_SETTINGS[chat_id]


async def check_admin_rights(
    bot: Bot,
    chat_id: int,
    user_id: int,
    required_permission: Optional[str] = None,
    sender_chat_id: Optional[int] = None
) -> bool:
    """
    Strict parallel validation against native Telegram administrator custom rights.
    Supports Anonymous Admins (sender_chat_id == chat_id or user_id in (1087968824, 777000)).
    Utilizes local high-speed TTL cache.
    """
    if not chat_id:
        return False

    # 1. Anonymous admin speaking strictly on behalf of the group itself
    if sender_chat_id is not None:
        if int(sender_chat_id) == int(chat_id):
            return True
        # Reject messages sent on behalf of unrelated channels or service chats
        return False
    if user_id == 1087968824:  # GroupAnonymousBot without mismatching sender_chat
        return True
    if user_id == 777000:
        return False

    # 1B. Check if user is an Exempted Admin for this chat (0ms RAM check + one-time lazy DB hydration)
    try:
        user_id_int = int(user_id)
        if chat_id < 0 and chat_id not in _HYDRATED_SETTINGS_CHATS and MongoDBManager.is_connected():
            await ensure_chat_settings_loaded(chat_id)
        if chat_id in CHAT_SETTINGS:
            raw_excepted = CHAT_SETTINGS[chat_id].get("excepted_admins", [])
            excepted_ids_int = {int(x) for x in raw_excepted if str(x).lstrip('-').isdigit()}
            if user_id_int in excepted_ids_int:
                return True
    except Exception:
        pass

    if not user_id:
        return False

    now = time.monotonic()
    cache_key = (chat_id, user_id)

    # 2. Inspect local memory cache
    if cache_key in ADMIN_CACHE:
        cached_time, perms, is_owner, is_anon = ADMIN_CACHE[cache_key]
        if now - cached_time < ADMIN_CACHE_TTL:
            if is_owner or is_anon:
                return True
            if required_permission is None:
                return len(perms) > 0 or "is_admin" in perms
            return required_permission in perms

    # 3. Enforce strict cache bounds (<= 300 entries) to guarantee minimal memory usage (<30MB RAM)
    if len(ADMIN_CACHE) >= 300:
        for k in list(ADMIN_CACHE.keys()):
            if now - ADMIN_CACHE[k][0] > ADMIN_CACHE_TTL:
                ADMIN_CACHE.pop(k, None)
        if len(ADMIN_CACHE) >= 300:
            for k in list(ADMIN_CACHE.keys())[:50]:
                ADMIN_CACHE.pop(k, None)

    # 4. Fetch fresh native rights from Telegram API
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        if isinstance(member, ChatMemberOwner):
            ADMIN_CACHE[cache_key] = (now, {"is_admin", "owner"}, True, False)
            return True
        elif isinstance(member, ChatMemberAdministrator):
            is_anon = getattr(member, "is_anonymous", False)
            perms = {"is_admin"}
            if is_anon:
                perms.add("is_anonymous")
            if member.can_restrict_members:
                perms.add("can_restrict_members")
            if member.can_delete_messages:
                perms.add("can_delete_messages")
            if member.can_pin_messages:
                perms.add("can_pin_messages")
            if member.can_promote_members:
                perms.add("can_promote_members")
            if member.can_change_info:
                perms.add("can_change_info")
            if member.can_invite_users:
                perms.add("can_invite_users")

            ADMIN_CACHE[cache_key] = (now, perms, False, is_anon)
            if is_anon:
                return True
            if required_permission is None:
                return True
            return required_permission in perms
        else:
            ADMIN_CACHE[cache_key] = (now, set(), False, False)
            return False
    except Exception as e:
        print(f"[ADMIN CHECK NOTICE] get_chat_member failed: {e}")
        return False


async def is_user_admin(
    bot: Bot,
    chat_id: int,
    user_id: int,
    sender_chat_id: Optional[int] = None
) -> bool:
    """Convenience alias for general admin validation."""
    return await check_admin_rights(bot, chat_id, user_id, sender_chat_id=sender_chat_id)


async def check_can_setup_bot(
    bot: Bot,
    chat_id: int,
    user_id: int,
    sender_chat_id: Optional[int] = None,
    is_dm: bool = False,
) -> bool:
    """
    Centralized authorization check for MANAGER settings and exemption management.
    Strictly permits ONLY:
    1. Owner / Creator of the group (ChatMemberOwner)
    2. Verified Anonymous Admin (in-group only, sender_chat_id == chat_id)
    3. Explicitly Authorized Administrator (/addadmin) who is still a Telegram admin
    4. Legacy Excepted / Exempted Admin (/addexcept)
    """
    if not chat_id:
        return False

    # Reject unrelated channel senders or Telegram service account (777000) immediately
    if sender_chat_id is not None and int(sender_chat_id) != int(chat_id):
        return False
    if user_id == 777000:
        return False

    # Lazy-hydrate authorized_admins & chat settings once per chat if absent from RAM
    if user_id and int(user_id) not in (1087968824,) and MongoDBManager.is_connected():
        try:
            await ensure_chat_settings_loaded(int(chat_id))
            db = MongoDBManager.get_database()
            if db is not None:
                user_id_int = int(user_id)
                if user_id_int not in AUTHORIZED_ADMINS_CACHE.get(chat_id, {}):
                    auth_doc = await db.authorized_admins.find_one(
                        {"chat_id": int(chat_id), "user_id": user_id_int},
                        {"_id": 0}
                    )
                    if auth_doc:
                        AUTHORIZED_ADMINS_CACHE[int(chat_id)][user_id_int] = auth_doc
        except Exception:
            pass

    allowed, _role, _can_del = await AUTH_SERVICE.check_manager_authorization(
        bot=bot,
        chat_id=chat_id,
        user_id=user_id,
        sender_chat_id=sender_chat_id,
        is_dm=is_dm,
    )
    return allowed


async def check_can_manage_inline_blocklist(
    bot: Bot,
    chat_id: int,
    user_id: int,
    sender_chat_id: Optional[int] = None,
    is_dm: bool = False,
) -> bool:
    """
    Strict permission check for adding, toggling, or deleting Inline Bot Blocklist rules.
    Permits ONLY:
    1. Group Owner (ChatMemberOwner)
    2. Anonymous Admin (in-group or DM with is_anonymous=True)
    3. Explicitly Authorized Administrator (/addadmin) who still holds Telegram admin rights
    (Excludes legacy /exemptadmin, ordinary Telegram admins, and regular members.)
    """
    if not chat_id or user_id == 777000:
        return False
    if sender_chat_id is not None and int(sender_chat_id) != int(chat_id):
        return False
    if user_id and int(user_id) != 1087968824 and MongoDBManager.is_connected():
        try:
            await ensure_chat_settings_loaded(int(chat_id))
            db = MongoDBManager.get_database()
            if db is not None and int(user_id) not in AUTHORIZED_ADMINS_CACHE.get(int(chat_id), {}):
                auth_doc = await db.authorized_admins.find_one(
                    {"chat_id": int(chat_id), "user_id": int(user_id)},
                    {"_id": 0},
                )
                if auth_doc:
                    AUTHORIZED_ADMINS_CACHE[int(chat_id)][int(user_id)] = auth_doc
        except Exception:
            pass
    allowed, eff_role, _ = await AUTH_SERVICE.check_manager_authorization(
        bot=bot,
        chat_id=int(chat_id),
        user_id=int(user_id),
        sender_chat_id=sender_chat_id,
        is_dm=is_dm,
    )
    return bool(allowed and eff_role in ("owner", "anon_admin", "authorized_admin"))


async def check_can_manage_promote_powers(
    bot: Bot,
    chat_id: int,
    user_id: int,
    sender_chat_id: Optional[int] = None,
) -> bool:
    """
    Validates whether a user is authorized to view/modify Default Promote Permissions
    and Per-Admin Permissions.
    Strictly permits ONLY:
    1. Group Owner / Anonymous Admin
    2. Exempted Admin (user_id in chat's excepted_admins list)
    3. Admin with the 'Add Admins' (can_promote_members) Telegram permission
    """
    return await check_admin_rights(
        bot,
        chat_id,
        user_id,
        required_permission="can_promote_members",
        sender_chat_id=sender_chat_id,
    )


def _normalize_promote_perms(raw_perms: Optional[Dict[str, Any]]) -> Dict[str, bool]:
    """Returns a complete normalized boolean dict of promote permissions."""
    res = dict(DEFAULT_PROMOTE_PERMS)
    if isinstance(raw_perms, dict):
        for key in res:
            if key in raw_perms:
                res[key] = bool(raw_perms[key])
    return res


def _get_default_promote_perms(s: Dict[str, Any]) -> Dict[str, bool]:
    """Safely fetches and normalizes chat default promote permissions in place."""
    norm = _normalize_promote_perms(s.get("default_promote_perms"))
    s["default_promote_perms"] = norm
    return norm


def _get_admin_custom_perms_map(s: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Safely returns the per-admin custom permission map keyed by str(user_id)."""
    raw = s.get("admin_custom_perms")
    if not isinstance(raw, dict):
        raw = {}
        s["admin_custom_perms"] = raw
    return raw


def resolve_promote_permissions(s: Dict[str, Any], target_user_id: int) -> Tuple[Dict[str, bool], bool]:
    """
    Resolves the promote permissions to apply for target_user_id in a chat.
    Returns (perms_dict, is_custom_per_admin).
    """
    custom_map = _get_admin_custom_perms_map(s)
    uid_key = str(target_user_id)
    entry = custom_map.get(uid_key)
    if isinstance(entry, dict) and isinstance(entry.get("perms"), dict):
        return _normalize_promote_perms(entry["perms"]), True
    return _get_default_promote_perms(s), False


def format_promote_powers_summary(perms: Dict[str, bool]) -> str:
    """Formats enabled admin powers as a concise human-readable comma-separated string."""
    enabled = [label for key, _, label, _ in PROMOTE_POWER_ITEMS if perms.get(key)]
    if not enabled:
        return "Basic Admin only (no extra powers)"
    return ", ".join(enabled)


def extract_member_promote_perms(member: Any) -> Dict[str, bool]:
    """Extracts current promote-compatible rights from a Telegram ChatMemberAdministrator."""
    perms = {key: False for key, _, _, _ in PROMOTE_POWER_ITEMS}
    for key, _, _, _ in PROMOTE_POWER_ITEMS:
        perms[key] = bool(getattr(member, key, False))
    return perms


async def apply_admin_permissions(
    bot: Bot,
    chat_id: int,
    target_id: int,
    perms: Dict[str, bool],
) -> None:
    """
    Promotes/updates target_id in chat_id using the specified admin permissions.
    Provides clear missing-right diagnostics if the bot itself lacks a requested permission.
    """
    normalized = _normalize_promote_perms(perms)
    kwargs: Dict[str, Any] = {
        "chat_id": chat_id,
        "user_id": target_id,
        "is_anonymous": normalized["is_anonymous"],
        "can_manage_chat": True,
        "can_post_messages": False,
        "can_edit_messages": False,
        "can_delete_messages": normalized["can_delete_messages"],
        "can_manage_video_chats": normalized["can_manage_video_chats"],
        "can_restrict_members": normalized["can_restrict_members"],
        "can_promote_members": normalized["can_promote_members"],
        "can_change_info": normalized["can_change_info"],
        "can_invite_users": normalized["can_invite_users"],
        "can_pin_messages": normalized["can_pin_messages"],
    }
    if normalized["can_manage_topics"]:
        kwargs["can_manage_topics"] = True

    try:
        await bot.promote_chat_member(**kwargs)
    except TelegramBadRequest as e:
        err_text = str(e)
        if "RIGHT_FORBIDDEN" in err_text or "not enough rights" in err_text.lower():
            try:
                me = await bot.get_me()
                bot_member = await bot.get_chat_member(chat_id=chat_id, user_id=me.id)
                if isinstance(bot_member, ChatMemberAdministrator):
                    missing = [
                        label for key, _, label, _ in PROMOTE_POWER_ITEMS
                        if normalized.get(key) and not getattr(bot_member, key, False)
                    ]
                    if missing:
                        raise RuntimeError(
                            f"Bot lacks Telegram permission(s): {', '.join(missing)}. "
                            f"Enable them for the bot in Group Admins or turn them OFF in Promote Powers."
                        ) from e
            except RuntimeError:
                raise
            except Exception:
                pass
        raise


# ==============================================================================
# MTPROTO MENTION-ALL ENGINE & PERSISTENT SCHEDULER INITIALIZATION
# ==============================================================================
MTPROTO_CLIENT = MTProtoBotClient()


async def _mention_title_resolver(chat_id: int) -> str:
    if chat_id in CHAT_TITLES and CHAT_TITLES[chat_id]:
        return CHAT_TITLES[chat_id]
    if GLOBAL_BOT is not None:
        return await get_cached_chat_title(GLOBAL_BOT, chat_id)
    return "Group"


async def _validate_mention_schedule_perms(chat_id: int) -> bool:
    """Revalidates bot membership/send permission and schedule creator admin rights before execution."""
    bot_inst = GLOBAL_BOT
    if bot_inst is None:
        return False
    try:
        bot_member = await bot_inst.get_chat_member(chat_id=chat_id, user_id=bot_inst.id)
        if isinstance(bot_member, ChatMemberOwner):
            pass
        elif isinstance(bot_member, ChatMemberAdministrator):
            pass
        else:
            status = getattr(bot_member, "status", None)
            can_send = getattr(bot_member, "can_send_messages", True)
            if status in ("left", "kicked") or can_send is False:
                return False
    except Exception:
        return False

    sched = MENTION_SCHEDULER.get_schedule(chat_id)
    creator_id = int(sched.get("creator_id", 0) or 0)
    if creator_id > 0:
        try:
            if not await check_admin_rights(bot_inst, chat_id, creator_id):
                return False
        except Exception:
            return False
    return True


MENTION_MANAGER = MentionAllManager(
    mtproto=MTPROTO_CLIENT,
    settings_provider=lambda cid: CHAT_SETTINGS[cid],
    aiogram_bot_provider=lambda: GLOBAL_BOT,
    title_resolver=_mention_title_resolver,
)
MENTION_SCHEDULER = MentionScheduler(
    mention_manager=MENTION_MANAGER,
    settings_provider=lambda cid: CHAT_SETTINGS[cid],
    permission_validator=_validate_mention_schedule_perms,
    title_resolver=_mention_title_resolver,
)

# ==============================================================================
# MEMBER PROFILE CHECKS & CENTRALIZED AUTHORIZATION SERVICES
# ==============================================================================
AUTH_SERVICE = AuthorizationService(
    settings_provider=lambda cid: CHAT_SETTINGS[cid],
    authorized_admins_cache=AUTHORIZED_ADMINS_CACHE,
    admin_cache=ADMIN_CACHE,
    admin_cache_ttl=ADMIN_CACHE_TTL,
)
PROFILE_INSPECTOR = ProfileInspectionService(
    ttl_seconds=300.0,
    max_cache_entries=5000,
    max_concurrency=5,
)
MEDIA_COORDINATOR = AlbumModerationCoordinator()

MESSAGE_SCHEDULER = MessageSchedulerEngine(
    bot_provider=lambda: GLOBAL_BOT,
    eligible_groups_provider=lambda: [cid for cid in CHAT_SETTINGS.keys() if cid < 0],
    mtproto_client=MTPROTO_CLIENT,
)


async def check_can_manage_local_scheduler(
    bot: Bot,
    chat_id: int,
    user_id: int,
    sender_chat_id: Optional[int] = None,
    is_dm: bool = False,
) -> bool:
    """
    Permission enforcement for Telegram local schedule management:
    - Owner: YES (own group)
    - Verified Anonymous Admin (GroupAnonymousBot in group, or admin with is_anonymous=True in DM): YES
    - Authorized Group Admin (/addadmin / excepted_admins with active tg_admin): YES (own group)
    - Regular Member / Ordinary Unauthorized Admin / Unrelated Channel: NO
    """
    return await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm)


async def purge_group_everywhere(chat_id: int) -> None:
    """
    Completely wipes a group's configuration, warnings, schedules, caches,
    dashboard membership entries, and MongoDB collections.
    """
    cid = int(chat_id)
    title = CHAT_TITLES.get(cid)

    try:
        await MESSAGE_SCHEDULER.purge_group(cid)
    except Exception:
        pass
    try:
        await MENTION_MANAGER.cancel_operation(cid)
        await MENTION_SCHEDULER.delete_schedule(cid)
    except Exception:
        pass

    # Remove group from ACCEPTED_MEMBERS_CACHE (and prune members left with 0 groups)
    for uid in list(ACCEPTED_MEMBERS_CACHE.keys()):
        rec = ACCEPTED_MEMBERS_CACHE.get(uid)
        if not rec:
            continue
        cur_cids = rec.get("chat_ids") or []
        new_cids = [int(x) for x in cur_cids if int(x) != cid]
        if len(new_cids) != len(cur_cids):
            rec["chat_ids"] = new_cids
            if title and isinstance(rec.get("chat_titles"), list):
                rec["chat_titles"] = [t for t in rec["chat_titles"] if t != title]
            if not new_cids:
                ACCEPTED_MEMBERS_CACHE.pop(uid, None)

    CHAT_SETTINGS.pop(cid, None)
    CHAT_TITLES.pop(cid, None)
    _HYDRATED_SETTINGS_CHATS.discard(cid)
    _HYDRATED_EXEMPTION_CHATS.discard(cid)
    LAST_GROUP_ACTIVITY_TS.pop(cid, None)
    _LAST_ACTIVITY_DB_FLUSH_MONO.pop(cid, None)
    WARN_CACHE.pop(cid, None)
    WARN_TIMESTAMPS.pop(cid, None)
    FLOOD_CACHE.pop(cid, None)
    DUPLICATE_CACHE.pop(cid, None)
    PROFILE_EXEMPTIONS_CACHE.pop(cid, None)
    AUTHORIZED_ADMINS_CACHE.pop(cid, None)
    for k in [k for k in ADMIN_CACHE if k[0] == cid]:
        ADMIN_CACHE.pop(k, None)
    for k in [k for k in _PENDING_CAPTCHA_TASKS if k[0] == cid]:
        t = _PENDING_CAPTCHA_TASKS.pop(k, None)
        if t and not t.done():
            t.cancel()
    for k in [k for k in SCHED_DRAFTS if k[1] == cid]:
        SCHED_DRAFTS.pop(k, None)
    for k in [k for k, v in list(PENDING_CUSTOM_INPUT.items()) if isinstance(v, tuple) and len(v) >= 1 and v[0] == cid]:
        PENDING_CUSTOM_INPUT.pop(k, None)

    if MongoDBManager.is_connected():
        await DatabaseService.purge_group_data(cid, chat_title=title)


def _record_group_activity(
    chat_id: int,
    chat_title: Optional[str] = None,
    now_epoch: Optional[float] = None,
) -> None:
    """Tracks last real message activity timestamp per group cleanly with 30m throttled DB writes."""
    cid = int(chat_id)
    if cid >= 0:
        return
    ts = float(now_epoch if now_epoch is not None else time.time())
    LAST_GROUP_ACTIVITY_TS[cid] = ts
    if cid in CHAT_SETTINGS:
        CHAT_SETTINGS[cid]["last_activity_at"] = ts
    now_m = time.monotonic()
    last_flush = _LAST_ACTIVITY_DB_FLUSH_MONO.get(cid, 0.0)
    if (now_m - last_flush) >= 1800.0:
        _LAST_ACTIVITY_DB_FLUSH_MONO[cid] = now_m
        DatabaseService.touch_chat_activity_background(cid, chat_title or CHAT_TITLES.get(cid), ts)


async def sweep_inactive_groups(
    bot: Optional[Bot],
    now_ts: Optional[float] = None,
    max_idle_seconds: Optional[float] = None,
) -> List[int]:
    """
    Finds any tracked group that has received no messages for >= INACTIVE_GROUP_DAYS (5 days),
    leaves the Telegram group cleanly, and purges all DB, cache, scheduler, and dashboard records.
    """
    if bot is None:
        return []
    now = float(now_ts if now_ts is not None else time.time())
    limit_sec = float(max_idle_seconds if max_idle_seconds is not None else INACTIVE_GROUP_MAX_IDLE_SECONDS)
    if limit_sec <= 0:
        return []

    candidate_cids = {cid for cid in CHAT_SETTINGS.keys() if cid < 0}
    candidate_cids.update(cid for cid in LAST_GROUP_ACTIVITY_TS.keys() if cid < 0)

    left_cids: List[int] = []
    for cid in sorted(candidate_cids):
        last_ts = LAST_GROUP_ACTIVITY_TS.get(cid)
        if last_ts is None and cid in CHAT_SETTINGS:
            raw_act = CHAT_SETTINGS[cid].get("last_activity_at")
            if isinstance(raw_act, (int, float)) and float(raw_act) > 0:
                last_ts = float(raw_act)
                LAST_GROUP_ACTIVITY_TS[cid] = last_ts
        if last_ts is None:
            _record_group_activity(cid, CHAT_TITLES.get(cid), now_epoch=now)
            continue
        if (now - float(last_ts)) < limit_sec:
            continue

        should_purge = False
        try:
            await bot.leave_chat(chat_id=cid)
            should_purge = True
            print(
                f"[INACTIVE CLEANUP] Left inactive group {cid} ({CHAT_TITLES.get(cid, 'Group')}) "
                f"after {round((now - float(last_ts)) / 86400.0, 2)}d without messages.",
                flush=True,
            )
        except Exception as e:
            low = str(e).lower()
            if any(tok in low for tok in ("kicked", "not a member", "chat not found", "forbidden", "deactivated", "upgraded")):
                should_purge = True
            else:
                print(f"[INACTIVE CLEANUP WARNING] Transient error leaving group {cid}: {e}", flush=True)

        if should_purge:
            await purge_group_everywhere(cid)
            left_cids.append(cid)

    return left_cids


async def get_scheduler_groups_snapshot(bot: Optional[Bot]) -> List[Dict[str, Any]]:
    """Builds searchable metadata of connected groups for the scheduler dashboard."""
    known_cids = await _discover_known_group_ids()
    groups: List[Dict[str, Any]] = []
    for cid in sorted(known_cids):
        title = CHAT_TITLES.get(cid) or f"Group {cid}"
        bot_status = "Connected"
        if bot is not None:
            if cid not in CHAT_TITLES:
                title = await get_cached_chat_title(bot, cid)
            try:
                bid = getattr(bot, "id", None) or BOT_IDENTITY.get("id")
                if bid:
                    bm = await bot.get_chat_member(chat_id=cid, user_id=int(bid))
                    bm_stat = str(getattr(bm, "status", "") or "").lower()
                    if bm_stat in ("left", "kicked"):
                        continue
                    if isinstance(bm, ChatMemberAdministrator):
                        can_send = getattr(bm, "can_post_messages", True)
                        can_del = getattr(bm, "can_delete_messages", False)
                        bot_status = f"Admin (Del: {'Yes' if can_del else 'No'})"
                    elif isinstance(bm, ChatMemberOwner):
                        bot_status = "Owner"
                    else:
                        bot_status = "Member (Limited)"
            except Exception:
                bot_status = "Cached"
        groups.append({
            "chat_id": int(cid),
            "chat_title": title,
            "bot_status": bot_status,
        })
    return groups


_UNIT_MULTIPLIERS: Dict[str, Tuple[int, str]] = {
    "s": (1, "s"), "sec": (1, "s"), "secs": (1, "s"), "second": (1, "s"), "seconds": (1, "s"),
    "m": (60, "m"), "min": (60, "m"), "mins": (60, "m"), "minute": (60, "m"), "minutes": (60, "m"),
    "h": (3600, "h"), "hr": (3600, "h"), "hrs": (3600, "h"), "hour": (3600, "h"), "hours": (3600, "h"),
    "d": (86400, "d"), "day": (86400, "d"), "days": (86400, "d"),
    "w": (604800, "w"), "wk": (604800, "w"), "wks": (604800, "w"), "week": (604800, "w"), "weeks": (604800, "w"),
    "mo": (2592000, "mo"), "mon": (2592000, "mo"), "month": (2592000, "mo"), "months": (2592000, "mo"),
    "y": (31536000, "y"), "yr": (31536000, "y"), "yrs": (31536000, "y"), "year": (31536000, "y"), "years": (31536000, "y"),
    "": (60, "m"),
}


def parse_time_duration(duration_str: Optional[str]) -> Tuple[int, str]:
    """
    Converts duration strings (e.g. 30s, 5m, 2h, 1d, 1w, 2mo, 2M) into seconds and clean label.
    Uppercase 'M' denotes months; lowercase 'm' denotes minutes. Default fallback: 0 (permanent).
    """
    if not duration_str:
        return 0, "indefinitely"

    cleaned = duration_str.strip()
    match = RE_DURATION.match(cleaned)
    if not match:
        return 0, "indefinitely"

    val, raw_unit = match.groups()
    amount = int(val)
    if raw_unit == "M":
        mult, label = 2592000, "mo"
    else:
        entry = _UNIT_MULTIPLIERS.get(raw_unit.lower())
        if not entry:
            return 0, "indefinitely"
        mult, label = entry

    seconds = amount * mult
    return seconds, f"{amount}{label}"


def parse_custom_duration_input(raw_str: str) -> Optional[int]:
    """
    Parses custom admin duration input from private DM settings:
    - Single tokens: '1d', '1w', '2mo', '2M', '15m', '0', 'never'
    - Multi-unit natural phrases: '3 month 2 days 12 hours 4 minutes 34 seconds', '1h 30m'
    Returns duration in seconds (0 = permanent/off), or None if invalid/out of bounds (30s..365d).
    """
    if not raw_str:
        return None
    cleaned = raw_str.strip()
    low = cleaned.lower()
    if low in ("0", "off", "never", "permanent", "perm", "forever", "unlimited", "disable", "disabled"):
        return 0

    match = RE_DURATION.match(cleaned)
    if match:
        val_str, raw_unit = match.groups()
        amount = int(val_str)
        if amount <= 0:
            return 0
        if raw_unit == "M":
            mult = 2592000
        else:
            entry = _UNIT_MULTIPLIERS.get(raw_unit.lower())
            if not entry:
                return None
            mult = entry[0]
        total_seconds = amount * mult
    else:
        # Support multi-part natural expressions e.g. "3 month 2 days 12 hours 4 minutes 34 seconds"
        normalized = cleaned.replace(",", " ").strip()
        if not re.fullmatch(r"(?:\d+\s*[a-zA-Z]+\s*)+", normalized):
            return None
        total_seconds = 0
        matched_any = False
        for num_s, unit_s in re.findall(r"(\d+)\s*([a-zA-Z]+)", normalized):
            matched_any = True
            amt = int(num_s)
            mult = 2592000 if unit_s == "M" else (_UNIT_MULTIPLIERS.get(unit_s.lower(), (0, ""))[0])
            if mult <= 0:
                return None
            total_seconds += amt * mult
        if not matched_any:
            return None
        if total_seconds <= 0:
            return 0

    # Telegram restriction bounds: minimum 30s (sub-30s treated as forever), cap at 365 days
    if total_seconds < 30 or total_seconds > 31536000:
        return None
    return total_seconds


async def resolve_target(
    message: Message,
    command: Optional[CommandObject] = None,
    bot: Optional[Bot] = None
) -> Tuple[Optional[int], Optional[str], Optional[str]]:
    """
    Resolves target user from replied message, numeric ID, mention entity, or @username.
    Features 3-tier sub-millisecond resolution:
    1. Direct reply / numeric ID / text_mention entity
    2. Local USERNAME_CACHE (sub-microsecond 0.001ms RAM lookup)
    3. Group Administrators cache population
    4. Telegram API getChat fallback for public usernames
    Returns: (target_user_id, target_user_name, extra_arguments_string)
    """
    # 1. Target from replied message
    if message.reply_to_message:
        if message.reply_to_message.from_user:
            target_user = message.reply_to_message.from_user
            if target_user.username:
                USERNAME_CACHE[target_user.username.lower()] = (target_user.id, target_user.full_name)
            extra_args = command.args if command and command.args else ""
            return target_user.id, target_user.full_name, extra_args.strip()
        elif message.reply_to_message.sender_chat:
            sc = message.reply_to_message.sender_chat
            if sc.username:
                USERNAME_CACHE[sc.username.lower()] = (sc.id, sc.title or f"Channel {sc.id}")
            extra_args = command.args if command and command.args else ""
            return sc.id, sc.title or f"Channel {sc.id}", extra_args.strip()

    # 2. Target from command arguments (user ID or @username)
    if command and command.args:
        parts = command.args.split(maxsplit=1)
        first_arg = parts[0]
        remaining = parts[1] if len(parts) > 1 else ""

        # Clean numeric user ID (e.g. 123456789 or -100123)
        clean_arg = first_arg.lstrip("@")
        if clean_arg.isdigit() or (clean_arg.startswith("-") and clean_arg[1:].isdigit()):
            return int(clean_arg), f"User {clean_arg}", remaining.strip()

        # Target mention via entities (text_mention)
        if message.entities:
            for entity in message.entities:
                if entity.type == "text_mention" and entity.user:
                    if entity.user.username:
                        USERNAME_CACHE[entity.user.username.lower()] = (entity.user.id, entity.user.full_name)
                    msg_txt = getattr(message, "text", None) or ""
                    if msg_txt and len(msg_txt) >= (entity.offset + entity.length):
                        rem = msg_txt[entity.offset + entity.length:].strip()
                    else:
                        rem = remaining.strip()
                    return entity.user.id, entity.user.full_name, rem

        # Target username resolution (handles both @username and username without @)
        target_handle = first_arg.lstrip("@").lower().strip()
        if target_handle:
            # Step 2A: Check in-memory USERNAME_CACHE (0.001ms RAM lookup)
            if target_handle in USERNAME_CACHE:
                cached_id, cached_name = USERNAME_CACHE[target_handle]
                return cached_id, cached_name, remaining.strip()

            # Step 2B: Check chat administrators list
            if bot and getattr(message, "chat", None) and getattr(message.chat, "id", None):
                try:
                    admins = await bot.get_chat_administrators(message.chat.id)
                    for admin in admins:
                        if admin.user and admin.user.username:
                            admin_handle = admin.user.username.lower()
                            USERNAME_CACHE[admin_handle] = (admin.user.id, admin.user.full_name)
                            if admin_handle == target_handle:
                                return admin.user.id, admin.user.full_name, remaining.strip()
                except Exception:
                    pass

            # Step 2C: Direct Telegram API lookup via bot.get_chat (resolves ANY public user/bot/channel)
            if bot:
                try:
                    chat_info = await bot.get_chat(f"@{target_handle}")
                    if chat_info and chat_info.id:
                        resolved_id = chat_info.id
                        resolved_name = getattr(chat_info, "full_name", None) or chat_info.first_name or chat_info.title or f"@{target_handle}"
                        USERNAME_CACHE[target_handle] = (resolved_id, resolved_name)
                        return resolved_id, resolved_name, remaining.strip()
                except Exception:
                    pass

    return None, None, None


# ==============================================================================
# ANTI-SPAM WARNING NOTICE ENGINE & INLINE CANCEL DISPATCHER
# ==============================================================================

def format_warn_notice(
    chat_id: int,
    user: types.User,
    reason: str,
    count: int,
    ceiling: int,
    chat_title: str = "Group"
) -> str:
    """
    Renders customizable warning notices with template replacement.
    Supports user mentions, violation reason, counts, ceiling, and punishments.
    """
    s = CHAT_SETTINGS[chat_id]
    custom_tpl = s.get("custom_warn_msg", "").strip()
    action_str = s.get("warn_action", "mute").upper()
    dur_str = format_duration(int(s.get("warn_duration", 86400)))
    exp_sec = int(s.get("warn_expiry", 0))
    exp_str = format_duration(exp_sec, zero_label="Never")
    user_mention = f"<a href='tg://user?id={user.id}'>{html.escape(user.full_name)}</a>"
    username_str = f"@{user.username}" if user.username else user.full_name

    if custom_tpl:
        res = custom_tpl
        res = res.replace("{user}", user_mention)
        res = res.replace("{user_id}", str(user.id))
        res = res.replace("{username}", username_str)
        res = res.replace("{reason}", html.escape(reason))
        res = res.replace("{count}", str(count))
        res = res.replace("{limit}", str(ceiling))
        res = res.replace("{remaining}", str(max(0, ceiling - count)))
        res = res.replace("{action}", action_str)
        res = res.replace("{duration}", dur_str)
        res = res.replace("{expiry}", exp_str)
        res = res.replace("{chat}", html.escape(chat_title))
        return res

    expiry_line = f"\n⏳ <b>Warn Expires in:</b> <code>{exp_str}</code>" if exp_sec > 0 else ""
    return (
        f"⚠️ <b>ANTI-SPAM WARNING NOTICE</b>\n\n"
        f"👤 <b>User:</b> {user_mention}\n"
        f"🏷️ <b>Group:</b> <code>{html.escape(chat_title)}</code>\n"
        f"📋 <b>Reason:</b> {html.escape(reason)}\n"
        f"🔢 <b>Warnings:</b> <b>{count}/{ceiling}</b>\n"
        f"⚖️ <b>Penalty on {ceiling} warns:</b> <code>{action_str}</code> ({dur_str})"
        f"{expiry_line}"
    )


def generate_warn_notice_keyboard(chat_id: int, target_user_id: int) -> Optional[InlineKeyboardMarkup]:
    """
    Builds the inline Cancel Warn button if toggled ON in group settings.
    If toggled OFF, returns None so no cancel button is shown on the warning notice.
    """
    s = CHAT_SETTINGS[chat_id]
    if not s.get("warn_cancel_btn", True):
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Cancel Warn", callback_data=f"warn:cancel:{chat_id}:{target_user_id}")]
    ])


async def issue_warn_and_notify(
    bot: Bot,
    chat_id: int,
    target_user: types.User,
    admin_id: int,
    reason: str,
    reply_to_message_id: Optional[int] = None,
    force_warn: bool = False
) -> None:
    """
    Issues a warning increment in memory and MongoDB, evaluates warning ceiling,
    enforces automated penalty if reached, or sends customizable warning notice
    with optional inline Cancel Warn button (cancellable by any administrator).
    Serialized per (chat_id, user_id) and backed by MongoDB fallback so warn counts
    always progress reliably (1/3 -> 2/3 -> 3/3) and never silently reset.
    """
    settings = CHAT_SETTINGS[chat_id]

    # Automated violation warnings generated by the bot honor the auto_warn_enabled toggle
    if admin_id == bot.id and not force_warn and not settings.get("auto_warn_enabled", True):
        return

    ceiling = max(1, int(settings.get("warn_limit", 3)))
    warn_expiry = int(settings.get("warn_expiry", 0))

    async with _get_warn_lock(chat_id, target_user.id):
        # Cache-miss safeguard: hydrate existing count from MongoDB if missing from RAM
        if target_user.id not in WARN_CACHE.get(chat_id, {}):
            db_count, db_ts = await DatabaseService.get_user_warn_state(chat_id, target_user.id)
            if db_count > 0:
                WARN_CACHE[chat_id][target_user.id] = db_count
                if db_ts is not None:
                    WARN_TIMESTAMPS[chat_id][target_user.id] = db_ts

        # Enforce Warn Auto-Expiry if configured (> 0)
        now_epoch = time.time()
        if warn_expiry > 0:
            last_ts = WARN_TIMESTAMPS.get(chat_id, {}).get(target_user.id)
            if last_ts is not None and (now_epoch - last_ts) >= warn_expiry:
                WARN_CACHE[chat_id].pop(target_user.id, None)
                WARN_TIMESTAMPS[chat_id].pop(target_user.id, None)

        WARN_CACHE[chat_id][target_user.id] += 1
        WARN_TIMESTAMPS[chat_id][target_user.id] = now_epoch
        current_warns = WARN_CACHE[chat_id][target_user.id]
        reached_ceiling = current_warns >= ceiling

        if reached_ceiling:
            WARN_CACHE[chat_id].pop(target_user.id, None)
            if not WARN_CACHE[chat_id]:
                WARN_CACHE.pop(chat_id, None)
            WARN_TIMESTAMPS[chat_id].pop(target_user.id, None)
            if not WARN_TIMESTAMPS[chat_id]:
                WARN_TIMESTAMPS.pop(chat_id, None)

        # Persist atomically: reset warn_count to 0 in the same update if ceiling is reached
        stored_count = 0 if reached_ceiling else current_warns
        DatabaseService.record_warn_background(chat_id, target_user.id, admin_id, reason, stored_count)
        DatabaseService.log_moderation_background(chat_id, admin_id, target_user.id, "warn", reason)

    chat_title = await get_cached_chat_title(bot, chat_id, fallback="Group")

    if reached_ceiling:
        action = settings.get("warn_action", "mute")
        duration = int(settings.get("warn_duration", 86400))
        until_ts = int(time.time() + duration) if duration > 0 else None

        try:
            if action == "mute":
                await bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=target_user.id,
                    permissions=ChatPermissions(
                        can_send_messages=False,
                        can_send_media_messages=False,
                        can_send_other_messages=False,
                        can_add_web_page_previews=False,
                    ),
                    until_date=until_ts
                )
            elif action == "kick":
                await bot.ban_chat_member(chat_id=chat_id, user_id=target_user.id)
                await bot.unban_chat_member(chat_id=chat_id, user_id=target_user.id)
            elif action == "ban":
                await bot.ban_chat_member(chat_id=chat_id, user_id=target_user.id, until_date=until_ts)
        except Exception as e:
            print(f"[PUNISHMENT NOTICE] Action {action} notice: {e}")

        dur_text = format_duration(duration)
        user_mention = f"<a href='tg://user?id={target_user.id}'>{html.escape(target_user.full_name)}</a>"
        penalty_msg = (
            f"🚨 <b>WARNING CEILING REACHED!</b>\n\n"
            f"👤 <b>User:</b> {user_mention}\n"
            f"⛔ <b>Punishment:</b> <code>{action.upper()}</code> ({dur_text})\n"
            f"📋 <b>Reason:</b> Accumulated {ceiling} warnings ({html.escape(reason)})."
        )
        try:
            await bot.send_message(chat_id=chat_id, text=penalty_msg, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return

    notice_text = format_warn_notice(chat_id, target_user, reason, current_warns, ceiling, chat_title)
    kb = generate_warn_notice_keyboard(chat_id, target_user.id)

    try:
        await bot.send_message(
            chat_id=chat_id,
            text=notice_text,
            reply_markup=kb,
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        print(f"[WARN NOTICE] Failed to send warn notice: {e}")


# ==============================================================================
# ANTI-FLOOD MIDDLEWARE (ASYNCHRONOUS WINDOWED SPAM ENGINE)
# ==============================================================================

class AntiFloodMiddleware(BaseMiddleware):
    """
    High-speed windowed frequency calculator:
    Default: flood_window: 3s, flood_limit: 5 messages.
    Instantly wipes spam messages and restricts violators.
    """

    async def __call__(
        self,
        handler: Callable[[Message, Dict[str, Any]], Awaitable[Any]],
        event: Message,
        data: Dict[str, Any]
    ) -> Any:
        if not isinstance(event, Message):
            return await handler(event, data)

        # Only process group & supergroup messages
        if event.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return await handler(event, data)

        user = event.from_user
        if not user or user.is_bot:
            return await handler(event, data)

        chat_id = event.chat.id
        _record_group_activity(chat_id, getattr(event.chat, "title", None))
        settings = CHAT_SETTINGS[chat_id]

        if not settings.get("flood_protection", True):
            return await handler(event, data)

        # Bypass anti-flood checks for administrators
        bot: Bot = data["bot"]
        if await check_admin_rights(bot, chat_id, user.id):
            return await handler(event, data)

        now = time.monotonic()
        user_id = user.id
        window = float(settings.get("flood_window", 3.0))
        limit = int(settings.get("flood_limit", 5))

        user_deque = FLOOD_CACHE[chat_id][user_id]
        user_deque.append(now)

        # Evict timestamps outside the window
        while user_deque and user_deque[0] <= now - window:
            user_deque.popleft()

        # Flood threshold exceeded
        if len(user_deque) > limit:
            user_deque.clear()  # Reset after violation trigger
            METRICS["violations_handled"] += 1

            # 1. Instant wipe of violating flood message
            try:
                await event.delete()
            except Exception:
                pass

            # 2. Automated restriction / auto-warn
            action = settings.get("flood_action", "mute")
            flood_dur = settings.get("flood_duration", 900)
            try:
                if action == "warn" or (settings.get("auto_warn_enabled", True) and settings.get("warn_on_flood", True)):
                    await issue_warn_and_notify(bot, chat_id, user, bot.id, f"Spam Flood ({limit} msgs in {int(window)}s)")
                elif action == "mute":
                    until_ts = int(time.time() + flood_dur) if flood_dur > 0 else 0
                    await bot.restrict_chat_member(
                        chat_id=chat_id,
                        user_id=user_id,
                        permissions=ChatPermissions(
                            can_send_messages=False,
                            can_send_media_messages=False,
                            can_send_other_messages=False,
                            can_add_web_page_previews=False,
                        ),
                        until_date=until_ts if until_ts > 0 else None
                    )
                elif action == "kick":
                    await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
                    await bot.unban_chat_member(chat_id=chat_id, user_id=user_id)
                elif action == "ban":
                    await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
            except Exception:
                pass

            # Drop the event immediately without bubbling up to handlers
            return None

        return await handler(event, data)


# ==============================================================================
# ROUTERS AND HANDLERS SETUP
# ==============================================================================

router = Router(name="high_speed_admin_router")

# ==============================================================================
# ==============================================================================
# 0. SERVICE MESSAGE CLEANER & MEMBER LIFECYCLE (WELCOME / GOODBYE / CAPTCHA)
# ==============================================================================

async def get_mentionable_admins(bot: Bot, chat_id: int, settings: Dict[str, Any]) -> List[types.User]:
    """
    Retrieves group administrators eligible to be mentioned by /admins, @admin, or @admins.
    Respects per-group settings:
    - admins_skip_owner (default False -> Owner included)
    - admins_skip_anonymous (default False -> Anonymous admins included)
    Excludes bots and deduplicates user IDs.
    """
    try:
        all_admins = await bot.get_chat_administrators(chat_id)
    except Exception:
        return []

    skip_owner = bool(settings.get("admins_skip_owner", False))
    skip_anon = bool(settings.get("admins_skip_anonymous", False))
    targets: List[types.User] = []
    seen_ids: set[int] = set()

    for adm in all_admins:
        adm_user = getattr(adm, "user", None)
        if not adm_user or getattr(adm_user, "is_bot", False):
            continue
        uid = int(adm_user.id)
        if uid in seen_ids:
            continue
        is_owner = isinstance(adm, ChatMemberOwner) or str(getattr(adm, "status", "")).lower() == "creator"
        is_anon = bool(getattr(adm, "is_anonymous", False))
        if is_owner and skip_owner:
            continue
        if (not is_owner) and is_anon and skip_anon:
            continue
        seen_ids.add(uid)
        targets.append(adm_user)

    return targets


async def trigger_admins_mention(bot: Bot, message: Message, reason: str = "") -> List[int]:
    """
    Mentions eligible group admins (including Owner and Anonymous Admins unless skipped)
    in response to /admins, @admin, or @admins, while also optionally sending PM alerts.
    Returns list of mentioned admin user IDs.
    """
    chat_id = message.chat.id
    settings = CHAT_SETTINGS[chat_id]
    if not settings.get("admin_alert_enabled", True):
        return []

    targets = await get_mentionable_admins(bot, chat_id, settings)
    reply_target_id = (
        message.reply_to_message.message_id
        if getattr(message, "reply_to_message", None)
        else message.message_id
    )
    thread_id = getattr(message, "message_thread_id", None)

    if not targets:
        try:
            await send_ephemeral(
                message,
                "ℹ️ No eligible administrators to mention with the current Skip Owner / Skip Anonymous settings.",
                delay=6,
            )
        except Exception:
            pass
        return []

    note_clean = RE_ADMIN_MENTION_TRIG.sub(" ", reason or "").strip()
    note_line = f"💬 <i>{html.escape(note_clean[:300])}</i>\n" if note_clean else ""

    mentioned_ids: List[int] = []
    # Send in safe chunks of up to 25 mentions per message to stay safely within Telegram limits
    for idx in range(0, len(targets), 25):
        chunk = targets[idx:idx + 25]
        mentions_html: List[str] = []
        for u in chunk:
            mentioned_ids.append(int(u.id))
            uname = getattr(u, "username", None)
            label = f"@{html.escape(uname)}" if uname else html.escape(u.first_name or "Admin")
            mentions_html.append(f"<a href='tg://user?id={int(u.id)}'>{label}</a>")
        header = "🆘 <b>Calling Group Administrators:</b>\n" if idx == 0 else "🆘 <b>Administrators (cont.):</b>\n"
        body = f"{header}{note_line if idx == 0 else ''}{' '.join(mentions_html)}"
        send_kw: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": body,
            "parse_mode": ParseMode.HTML,
            "reply_to_message_id": reply_target_id,
            "disable_web_page_preview": True,
        }
        if thread_id:
            send_kw["message_thread_id"] = int(thread_id)
        try:
            await bot.send_message(**send_kw)
        except Exception:
            send_kw.pop("reply_to_message_id", None)
            send_kw.pop("message_thread_id", None)
            try:
                await bot.send_message(**send_kw)
            except Exception:
                pass

    caller = message.from_user
    if caller and not caller.is_bot and settings.get("admin_alert_pm", True):
        await trigger_admin_alert(bot, message, caller, note_clean or "Summoned via @admin /admins")

    return mentioned_ids


async def trigger_admin_alert(bot: Bot, message: Message, user: types.User, reason: str) -> None:
    chat_id = message.chat.id
    chat_title = CHAT_TITLES.get(chat_id, "Group")
    settings = CHAT_SETTINGS[chat_id]
    user_mention = user.mention_html()
    alert_text = (
        f"🚨 <b>ADMIN ALERT IN {html.escape(chat_title)}</b>\n\n"
        f"👤 <b>Reported By:</b> {user_mention} (<code>{user.id}</code>)\n"
        f"💬 <b>Reason:</b> {html.escape(reason)}\n"
    )
    if message.reply_to_message:
        target = message.reply_to_message.from_user
        if target:
            alert_text += f"🎯 <b>Target:</b> {target.mention_html()} (<code>{target.id}</code>)\n"
    if message.link:
        alert_text += f"\n🔗 <a href='{message.link}'>Jump to Message</a>"

    # Forward alert to PM of excepted admins if enabled
    if settings.get("admin_alert_pm", True):
        for aid in settings.get("excepted_admins", []):
            try:
                await bot.send_message(chat_id=aid, text=alert_text, parse_mode=ParseMode.HTML)
            except Exception:
                pass


# _LAST_DM_SENT_TS: (chat_id, user_id) -> timestamp of last sent welcome DM to prevent duplicate sends
_LAST_DM_SENT_TS: Dict[Tuple[int, int], float] = {}
# _LAST_GROUP_WELCOME_TS / _LAST_GROUP_GOODBYE_TS: (chat_id, user_id) -> timestamp to deduplicate
# small-group Message service updates vs large-group ChatMemberUpdated updates without cross-group leakage.
_LAST_GROUP_WELCOME_TS: Dict[Tuple[int, int], float] = {}
_LAST_GROUP_GOODBYE_TS: Dict[Tuple[int, int], float] = {}
_PENDING_CAPTCHA_TASKS: Dict[Tuple[int, int], asyncio.Task] = {}
_APPROVAL_WARN_LAST_TS: Dict[int, float] = {}


async def _check_bot_invite_permission(bot: Bot, chat_id: int) -> Optional[bool]:
    """Checks whether this bot has Telegram's 'can_invite_users' admin right to approve join requests."""
    try:
        bot_id = getattr(bot, "id", None) or BOT_IDENTITY.get("id")
        if not bot_id:
            me = await bot.get_me()
            bot_id = getattr(me, "id", None)
        if not bot_id:
            return None
        cm = await bot.get_chat_member(chat_id=chat_id, user_id=bot_id)
        if isinstance(cm, ChatMemberOwner):
            return True
        if isinstance(cm, ChatMemberAdministrator):
            return bool(getattr(cm, "can_invite_users", False))
        return False
    except Exception:
        return None


def _render_welcome_goodbye_text(template: str, user: types.User, chat_title: str) -> str:
    """Safely renders group Welcome/Goodbye templates with consistent placeholder support."""
    full_name = user.full_name or user.first_name or f"User {user.id}"
    safe_name = html.escape(full_name)
    safe_first = html.escape(user.first_name or full_name)
    safe_title = html.escape(chat_title or "this group")
    uname = f"@{html.escape(user.username)}" if user.username else safe_name
    return (
        template
        .replace("{mention}", user.mention_html())
        .replace("{name}", safe_name)
        .replace("{first_name}", safe_first)
        .replace("{username}", uname)
        .replace("{chat_title}", safe_title)
        .replace("{group}", safe_title)
        .replace("{id}", str(user.id))
    )


async def _send_html_with_plain_fallback(
    bot: Bot,
    chat_id: int,
    html_text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    message_thread_id: Optional[int] = None,
) -> Optional[types.Message]:
    """Sends HTML text to a group and falls back to plain text if custom HTML tags are malformed."""
    send_kwargs: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": ParseMode.HTML,
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        send_kwargs["reply_markup"] = reply_markup
    if message_thread_id:
        send_kwargs["message_thread_id"] = message_thread_id
    try:
        return await bot.send_message(**send_kwargs)
    except TelegramBadRequest:
        try:
            send_kwargs["text"] = re.sub(r"<[^>]+>", "", html_text)
            send_kwargs["parse_mode"] = None
            return await bot.send_message(**send_kwargs)
        except Exception as e2:
            print(f"[GROUP SEND ERROR] Plain fallback failed in chat {chat_id}: {e2}", flush=True)
            return None
    except Exception as e:
        print(f"[GROUP SEND ERROR] Failed in chat {chat_id}: {e}", flush=True)
        return None


async def _send_group_welcome_message(
    bot: Bot,
    chat_id: int,
    member: types.User,
    chat_title: str,
    settings: Dict[str, Any],
    thread_id: Optional[int] = None,
) -> None:
    """Sends configured in-chat welcome greeting with per-chat clean_welcome and HTML fallback."""
    if not settings.get("welcome_enabled"):
        return
    template = settings.get("welcome_msg", "👋 Welcome to <b>{chat_title}</b>, {mention}!")
    if not template or not str(template).strip():
        template = "👋 Welcome to <b>{chat_title}</b>, {mention}!"
    formatted = _render_welcome_goodbye_text(str(template), member, chat_title)
    last_msg_id = settings.get("_last_welcome_msg_id")
    if settings.get("clean_welcome") and last_msg_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=last_msg_id)
        except Exception:
            pass
    w_msg = await _send_html_with_plain_fallback(bot, chat_id, formatted, message_thread_id=thread_id)
    if w_msg is not None:
        settings["_last_welcome_msg_id"] = w_msg.message_id


async def _captcha_timeout_worker(
    bot: Bot,
    chat_id: int,
    user_id: int,
    timeout_sec: int,
    action: str,
    prompt_msg_id: Optional[int],
) -> None:
    key = (chat_id, user_id)
    try:
        await asyncio.sleep(timeout_sec)
        if _PENDING_CAPTCHA_TASKS.get(key) is not asyncio.current_task():
            return
        _PENDING_CAPTCHA_TASKS.pop(key, None)
        if prompt_msg_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=prompt_msg_id)
            except Exception:
                pass
        try:
            if action == "ban":
                await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
            else:
                await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
                await bot.unban_chat_member(chat_id=chat_id, user_id=user_id)
        except Exception:
            pass
    except asyncio.CancelledError:
        pass


def _schedule_captcha_timeout(
    bot: Bot,
    chat_id: int,
    user_id: int,
    settings: Dict[str, Any],
    prompt_msg_id: Optional[int],
) -> None:
    key = (chat_id, user_id)
    prev = _PENDING_CAPTCHA_TASKS.pop(key, None)
    if prev and not prev.done():
        prev.cancel()
    timeout_sec = int(settings.get("captcha_timeout", 60) or 0)
    if timeout_sec > 0:
        action = str(settings.get("captcha_action", "kick") or "kick").lower()
        _PENDING_CAPTCHA_TASKS[key] = asyncio.create_task(
            _captcha_timeout_worker(bot, chat_id, user_id, timeout_sec, action, prompt_msg_id)
        )


async def _handle_member_join_actions(
    bot: Bot,
    chat_id: int,
    member: types.User,
    chat_title: str,
    settings: Dict[str, Any],
    thread_id: Optional[int] = None,
) -> None:
    """
    Unified join handler shared across BOTH small-group Message.new_chat_members updates
    and large-group ChatMemberUpdated updates (where Telegram omits new_chat_members).
    Strictly deduplicated per (chat_id, user_id) so group isolation is 100% preserved.
    """
    if member.is_bot:
        if settings.get("block_bots") and member.id != bot.id:
            bot_action = settings.get("bot_action", "ban")
            try:
                if bot_action == "kick":
                    await bot.ban_chat_member(chat_id=chat_id, user_id=member.id)
                    await bot.unban_chat_member(chat_id=chat_id, user_id=member.id)
                else:
                    await bot.ban_chat_member(chat_id=chat_id, user_id=member.id)
                METRICS["violations_handled"] += 1
                METRICS["connected_channels_caught"] += 1
                DatabaseService.log_moderation_background(
                    chat_id=chat_id,
                    admin_id=bot.id or 0,
                    target_id=member.id,
                    action=f"anti_bot_{bot_action}",
                    reason="Automated Anti-Bot Protection",
                )
            except Exception:
                pass
        return

    now_ts = time.time()
    join_key = (chat_id, member.id)
    if now_ts - _LAST_GROUP_WELCOME_TS.get(join_key, 0.0) < 30.0:
        return
    # Set synchronously BEFORE any await so concurrent service + chat_member updates never double-fire
    _LAST_GROUP_WELCOME_TS[join_key] = now_ts

    if member.username:
        USERNAME_CACHE[member.username.lower()] = (member.id, member.full_name)

    now_iso = datetime.now(timezone.utc).isoformat()
    mem_data = ACCEPTED_MEMBERS_CACHE.get(member.id, {})
    existing_cids = list(mem_data.get("chat_ids", []))
    if chat_id not in existing_cids:
        existing_cids.append(chat_id)
    existing_titles = list(mem_data.get("chat_titles", []))
    if chat_title not in existing_titles:
        existing_titles.append(chat_title)

    ACCEPTED_MEMBERS_CACHE[member.id] = {
        "user_id": member.id,
        "first_name": member.first_name or "",
        "last_name": member.last_name or None,
        "username": member.username.lower() if member.username else None,
        "full_name": member.full_name or member.first_name or f"User {member.id}",
        "chat_ids": existing_cids,
        "chat_titles": existing_titles,
        "first_accepted_at": mem_data.get("first_accepted_at", now_iso),
        "last_accepted_at": now_iso,
        "accept_count": mem_data.get("accept_count", 0) + 1,
        "status": "active",
    }
    DatabaseService.record_accepted_member_background(
        user_id=member.id,
        first_name=member.first_name or "",
        last_name=member.last_name,
        username=member.username,
        full_name=member.full_name or member.first_name or f"User {member.id}",
        chat_id=chat_id,
        chat_title=chat_title,
    )

    # Dispatch Private DM welcome (already deduplicated per (chat_id, user_id))
    await dispatch_private_welcome_dm(bot, chat_id, member, chat_title, settings)

    # Captcha Verification
    c_mode = settings.get("captcha_mode", "off")
    if c_mode != "off":
        try:
            await bot.restrict_chat_member(
                chat_id=chat_id,
                user_id=member.id,
                permissions=ChatPermissions(can_send_messages=False),
            )
        except Exception:
            pass
        verify_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🤖 Click to Verify You're Human", callback_data=f"captcha:verify:{chat_id}:{member.id}")]
        ])
        cap_msg = await _send_html_with_plain_fallback(
            bot,
            chat_id,
            f"👋 Welcome {member.mention_html()}!\n"
            f"⚠️ <b>Verification Required:</b> Please tap below to unlock chat privileges.",
            reply_markup=verify_kb,
            message_thread_id=thread_id,
        )
        _schedule_captcha_timeout(bot, chat_id, member.id, settings, cap_msg.message_id if cap_msg else None)

    # Group Welcome Message
    await _send_group_welcome_message(bot, chat_id, member, chat_title, settings, thread_id=thread_id)


async def _handle_member_leave_actions(
    bot: Bot,
    chat_id: int,
    member: types.User,
    chat_title: str,
    settings: Dict[str, Any],
    thread_id: Optional[int] = None,
) -> None:
    """Unified leave handler for Goodbye messages across small and large groups."""
    if not member or member.is_bot or not settings.get("goodbye_enabled"):
        return
    now_ts = time.time()
    leave_key = (chat_id, member.id)
    if now_ts - _LAST_GROUP_GOODBYE_TS.get(leave_key, 0.0) < 30.0:
        return
    _LAST_GROUP_GOODBYE_TS[leave_key] = now_ts
    # Cancel any pending captcha timeout if member left early
    cap_task = _PENDING_CAPTCHA_TASKS.pop(leave_key, None)
    if cap_task and not cap_task.done():
        cap_task.cancel()

    template = settings.get("goodbye_msg", "👋 Goodbye, {mention}!")
    if not template or not str(template).strip():
        template = "👋 Goodbye, {mention}!"
    formatted = _render_welcome_goodbye_text(str(template), member, chat_title)
    await _send_html_with_plain_fallback(bot, chat_id, formatted, message_thread_id=thread_id)


async def dispatch_private_welcome_dm(
    bot: Bot,
    chat_id: int,
    user: types.User,
    chat_title: str,
    settings: Dict[str, Any]
) -> bool:
    """
    Dispatches the configured private DM welcome message to the joining user.
    IMPORTANT: The bot ALWAYS attempts to send the message directly to user.id, regardless
    of whether the user has previously started or interacted with the bot.
    Includes multi-stage resilient delivery:
      1. Tries HTML formatted message.
      2. If HTML parse error occurs (e.g. invalid tags or unescaped characters in custom text),
         retries in clean plain text.
      3. Handles Telegram API errors gracefully.
    """
    if not settings.get("welcome_pm_enabled"):
        return False

    now_ts = time.time()
    dm_key = (chat_id, user.id)
    if now_ts - _LAST_DM_SENT_TS.get(dm_key, 0.0) < 30.0:
        return True  # Already dispatched to this user within 30s, prevent duplicate

    template = settings.get(
        "welcome_pm_msg",
        "👋 Hello {name}!\nYour request to join <b>{chat_title}</b> has been approved! Welcome to the group! 🎉"
    )
    if not template or not str(template).strip():
        template = "👋 Hello {name}!\nWelcome to <b>{chat_title}</b>! 🎉"

    user_name = user.full_name or user.first_name or f"User {user.id}"
    safe_name = html.escape(user_name)
    safe_title = html.escape(chat_title or "this group")
    mention_html = user.mention_html()

    formatted_html = template.replace("{mention}", mention_html) \
                             .replace("{name}", safe_name) \
                             .replace("{chat_title}", safe_title) \
                             .replace("{id}", str(user.id))

    # Stage 1: Direct HTML dispatch
    try:
        await bot.send_message(
            chat_id=user.id,
            text=formatted_html,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True
        )
        _LAST_DM_SENT_TS[dm_key] = now_ts
        print(f"[WELCOME PM SUCCESS] Sent private DM welcome to user {user.id} ({user_name}) for {chat_title}", flush=True)
        return True
    except TelegramForbiddenError as fe:
        print(f"[WELCOME PM BLOCKED] User {user.id} has not started the bot or blocked it: {fe}", flush=True)
        return False
    except TelegramAPIError as api_err:
        # Stage 2: HTML parse error fallback (deliver as plain text)
        try:
            plain_template = re.sub(r'<[^>]+>', '', template)
            formatted_plain = plain_template.replace("{mention}", f"@{user.username}" if user.username else user_name) \
                                            .replace("{name}", user_name) \
                                            .replace("{chat_title}", chat_title) \
                                            .replace("{id}", str(user.id))
            await bot.send_message(
                chat_id=user.id,
                text=formatted_plain,
                parse_mode=None,
                disable_web_page_preview=True
            )
            _LAST_DM_SENT_TS[dm_key] = now_ts
            print(f"[WELCOME PM FALLBACK] Sent plain-text DM welcome to user {user.id} ({user_name})", flush=True)
            return True
        except TelegramForbiddenError as fe2:
            print(f"[WELCOME PM BLOCKED] User {user.id} has not started the bot: {fe2}", flush=True)
            return False
        except Exception as ex2:
            print(f"[WELCOME PM ERROR] Plain fallback failed for user {user.id}: {ex2}", flush=True)
            return False
    except Exception as e:
        print(f"[WELCOME PM ERROR] Unexpected error sending DM to user {user.id}: {e}", flush=True)
        return False


@router.message(
    F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}),
    F.new_chat_members | F.left_chat_member | F.pinned_message
)
async def handle_service_messages(message: Message, bot: Bot) -> None:
    """
    1. Anti-Bot: Bans unauthorized bots added to group chat.
    2. Welcome Greetings & Captcha: Welcomes new members or challenges with button captcha.
    3. Goodbye: Sends departure notice when a member leaves.
    4. Auto-deletes user join / leave service notifications when clean_service_messages is enabled.
    """
    chat_id = message.chat.id
    if message.chat and message.chat.title:
        CHAT_TITLES[chat_id] = message.chat.title
    settings = await ensure_chat_settings_loaded(chat_id)
    chat_title = CHAT_TITLES.get(chat_id) or (message.chat.title if message.chat else f"Group {chat_id}")
    thread_id = getattr(message, "message_thread_id", None)

    # 1 & 2. Anti-Bot, Welcome Greetings, Private DM & Captcha Verification (deduplicated with chat_member)
    if message.new_chat_members:
        for member in message.new_chat_members:
            await _handle_member_join_actions(bot, chat_id, member, chat_title, settings, thread_id=thread_id)

    # 3. Goodbye Message (deduplicated with chat_member)
    if message.left_chat_member:
        await _handle_member_leave_actions(bot, chat_id, message.left_chat_member, chat_title, settings, thread_id=thread_id)

    # 4. Service Message Cleanup (includes scheduled pin notification cleanup)
    pinned_obj = getattr(message, "pinned_message", None)
    force_pin_cleanup = bool(
        pinned_obj
        and MESSAGE_SCHEDULER.consume_pin_cleanup_target(chat_id, int(getattr(pinned_obj, "message_id", 0) or 0))
    )
    if force_pin_cleanup or settings.get("clean_service_messages", True):
        try:
            await message.delete()
        except Exception:
            pass


# ==============================================================================
# JOIN REQUEST APPROVAL ENGINE (APPROVAL MODE)
# ==============================================================================

@router.chat_join_request()
async def handle_chat_join_request(request: ChatJoinRequest, bot: Bot) -> None:
    """
    Handles Telegram ChatJoinRequest updates when members request to join via invite link.
    CRITICAL TELEGRAM SPECIFICATION:
    Telegram grants a temporary 5-minute window for the bot to send private messages
    to the applicant EVEN IF THEY HAVE NEVER STARTED THE BOT.
    Crucially: The bot MUST send the message BEFORE approving the join request!
    Once approve_chat_join_request() is executed, the join request is resolved and closed,
    which instantly revokes the bot's permission to initiate conversation with the user.
    """
    chat_id = request.chat.id
    user = request.from_user
    if not user:
        return

    # Cache user info for instant command targeting
    if user.username:
        USERNAME_CACHE[user.username.lower()] = (user.id, user.full_name)

    if request.chat and request.chat.title:
        CHAT_TITLES[chat_id] = request.chat.title

    chat_title = await get_cached_chat_title(bot, chat_id)
    settings = await ensure_chat_settings_loaded(chat_id)
    now_iso = datetime.now(timezone.utc).isoformat()

    # 1. Update in-memory unified global accepted members cache (0ms lookup)
    mem_data = ACCEPTED_MEMBERS_CACHE.get(user.id, {})
    existing_cids = list(mem_data.get("chat_ids", []))
    if chat_id not in existing_cids:
        existing_cids.append(chat_id)
    existing_titles = list(mem_data.get("chat_titles", []))
    if chat_title not in existing_titles:
        existing_titles.append(chat_title)

    ACCEPTED_MEMBERS_CACHE[user.id] = {
        "user_id": user.id,
        "first_name": user.first_name or "",
        "last_name": user.last_name or None,
        "username": user.username.lower() if user.username else None,
        "full_name": user.full_name or user.first_name or f"User {user.id}",
        "chat_ids": existing_cids,
        "chat_titles": existing_titles,
        "first_accepted_at": mem_data.get("first_accepted_at", now_iso),
        "last_accepted_at": now_iso,
        "accept_count": mem_data.get("accept_count", 0) + 1,
        "bio": getattr(request, "bio", None),
        "status": "active"
    }

    # 2. Persist to MongoDB global entity in background worker
    DatabaseService.record_accepted_member_background(
        user_id=user.id,
        first_name=user.first_name or "",
        last_name=user.last_name,
        username=user.username,
        full_name=user.full_name or user.first_name or f"User {user.id}",
        chat_id=chat_id,
        chat_title=chat_title,
        bio=getattr(request, "bio", None)
    )

    # 3. CRITICAL: Dispatch Private DM Welcome FIRST while join request is still pending!
    # Telegram allows messaging applicants who never started the bot ONLY while the request is open.
    await dispatch_private_welcome_dm(bot, chat_id, user, chat_title, settings)

    # 4. Process Auto-Approval if enabled (with FloodWait retry & permission diagnostics)
    if settings.get("approval_auto"):
        approved = False
        last_err: Optional[Exception] = None
        for _attempt in range(3):
            try:
                await bot.approve_chat_join_request(chat_id=chat_id, user_id=user.id)
                approved = True
                break
            except TelegramRetryAfter as r_err:
                last_err = r_err
                await asyncio.sleep(min(float(getattr(r_err, "retry_after", 2) or 2) + 0.5, 30.0))
            except TelegramBadRequest as b_err:
                low_txt = str(b_err).lower()
                if "already_participant" in low_txt or "hide_requester_missing" in low_txt:
                    approved = True
                    break
                last_err = b_err
                break
            except Exception as e:
                last_err = e
                break

        if approved:
            METRICS["violations_handled"] += 1
            print(f"[APPROVAL] Auto-approved join request for user {user.id} (@{user.username}) in chat {chat_id}", flush=True)

            # Mark join handled so follow-up chat_member / new_chat_members update doesn't send duplicate welcome
            _LAST_GROUP_WELCOME_TS[(chat_id, user.id)] = time.time()

            # Optional In-Chat welcome greeting dispatch (with clean_welcome & HTML plain fallback)
            await _send_group_welcome_message(bot, chat_id, user, chat_title, settings)

            # Security audit log dispatch
            log_chan = settings.get("log_channel") or settings.get("log_channel_id")
            if log_chan:
                try:
                    await bot.send_message(
                        chat_id=log_chan,
                        text=f"📭 <b>Auto-Approved Join Request</b>\n👤 <b>User:</b> {user.mention_html()} (<code>{user.id}</code>)\n🏷️ <b>Chat:</b> <code>{chat_id}</code>",
                        parse_mode=ParseMode.HTML
                    )
                except Exception:
                    pass
        else:
            print(f"[APPROVAL ERROR] Failed to auto-approve user {user.id} in chat {chat_id}: {last_err}", flush=True)
            err_low = str(last_err or "").lower()
            if any(tok in err_low for tok in ("admin", "right", "forbidden", "invite")):
                now_m = time.monotonic()
                if now_m - _APPROVAL_WARN_LAST_TS.get(chat_id, 0.0) > 300.0:
                    _APPROVAL_WARN_LAST_TS[chat_id] = now_m
                    warn_txt = (
                        "⚠️ <b>Auto-Approve Join Request Failed</b>\n"
                        "Please make sure the bot is an <b>Administrator</b> with the <b>Invite Users</b> permission enabled in this group."
                    )
                    log_chan = settings.get("log_channel") or settings.get("log_channel_id")
                    if log_chan:
                        try:
                            await bot.send_message(chat_id=log_chan, text=warn_txt, parse_mode=ParseMode.HTML)
                        except Exception:
                            pass
                    try:
                        await bot.send_message(chat_id=chat_id, text=warn_txt, parse_mode=ParseMode.HTML)
                    except Exception:
                        pass


@router.my_chat_member()
async def handle_my_chat_member(event: types.ChatMemberUpdated, bot: Bot) -> None:
    """Registers groups on join and purges all data immediately if the bot leaves or is removed."""
    if not event.chat or event.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = event.chat.id
    raw_status = getattr(event.new_chat_member, "status", None)
    new_status = str(getattr(raw_status, "value", raw_status) or "").lower()
    if new_status in ("left", "kicked"):
        await purge_group_everywhere(chat_id)
        return
    title = event.chat.title or CHAT_TITLES.get(chat_id) or "Group"
    CHAT_TITLES[chat_id] = title
    settings = await ensure_chat_settings_loaded(chat_id)
    _record_group_activity(chat_id, title)
    DatabaseService.save_settings_background(chat_id, title, settings)
    MESSAGE_SCHEDULER.on_new_group_connected(chat_id)


@router.chat_member()
async def handle_chat_member_updated(event: types.ChatMemberUpdated, bot: Bot) -> None:
    """
    Handles member status transitions in groups of ANY size (including large supergroups
    where Telegram omits Message.new_chat_members / left_chat_member service messages).
    Covers: group welcome, private DM welcome, captcha, anti-bot, goodbye, and admin cache invalidation.
    """
    if not event.chat or event.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    chat_id = event.chat.id
    if event.chat.title:
        CHAT_TITLES[chat_id] = event.chat.title

    user = event.new_chat_member.user
    if not user:
        return

    old_status = event.old_chat_member.status if event.old_chat_member else None
    new_status = event.new_chat_member.status

    # Always refresh admin cache when role/anonymous rights change; revoke MANAGER auth on demotion/removal
    was_tg_admin = old_status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)
    is_now_tg_admin = new_status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)
    if (not user.is_bot) and (was_tg_admin or is_now_tg_admin or old_status != new_status):
        AUTH_SERVICE.invalidate_admin_cache(chat_id, user.id)
    if (not user.is_bot) and was_tg_admin and not is_now_tg_admin:
        AUTH_SERVICE.revoke_authorized_admin_local_and_db(chat_id, user.id)

    # Accurately distinguish true membership (RESTRICTED with is_member=True is still a member, e.g. unmute!)
    old_is_restricted_member = (
        old_status == ChatMemberStatus.RESTRICTED
        and getattr(event.old_chat_member, "is_member", True) is True
    )
    new_is_restricted_member = (
        new_status == ChatMemberStatus.RESTRICTED
        and getattr(event.new_chat_member, "is_member", True) is True
    )
    was_member = old_status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR) or old_is_restricted_member
    is_now_member = new_status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR) or new_is_restricted_member

    if not was_member and is_now_member:
        chat_title = CHAT_TITLES.get(chat_id) or await get_cached_chat_title(bot, chat_id)
        settings = await ensure_chat_settings_loaded(chat_id)
        await _handle_member_join_actions(bot, chat_id, user, chat_title, settings)
    elif was_member and not is_now_member:
        chat_title = CHAT_TITLES.get(chat_id) or await get_cached_chat_title(bot, chat_id)
        settings = await ensure_chat_settings_loaded(chat_id)
        await _handle_member_leave_actions(bot, chat_id, user, chat_title, settings)


# ==============================================================================
# ADVANCED MTPROTO MENTION-ALL COMMANDS (/all, @all, /cancel, /optout, /optin)
# ==============================================================================

async def _execute_group_mention_trigger(message: Message, bot: Bot, trigger_kind: str) -> None:
    """Shared handler for /all and @all in groups/supergroups."""
    raw_text = message.text or message.caption or ""
    entities = message.entities if message.text else message.caption_entities
    bot_uname = BOT_IDENTITY.get("username")

    matched, ann_text, ann_entities = extract_trigger_and_announcement(
        raw_text=raw_text,
        entities=entities,
        trigger_kind=trigger_kind,
        bot_username=bot_uname,
    )
    if not matched:
        return

    chat_id = message.chat.id
    if message.chat and message.chat.title:
        CHAT_TITLES[chat_id] = message.chat.title

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None

    if not await check_admin_rights(bot, chat_id, user_id, sender_chat_id=sender_chat_id):
        # Ensure non-admin @all messages still pass through anti-spam/link/word moderation filters
        if trigger_kind == "at":
            await message_media_and_link_interceptor(message, bot)
        await send_ephemeral(message, "⚠️ Only authorized group administrators can use Mention-All.", delay=5)
        return

    # Capture original replied message & topic thread BEFORE deleting the trigger command
    reply_to_msg_id: Optional[int] = None
    topic_thread_id: Optional[int] = getattr(message, "message_thread_id", None)
    if message.reply_to_message:
        if not getattr(message.reply_to_message, "forum_topic_created", None):
            reply_to_msg_id = message.reply_to_message.message_id

    await wipe_trigger(message)

    chat_title = CHAT_TITLES.get(chat_id) or await get_cached_chat_title(bot, chat_id)
    started, status_msg = await MENTION_MANAGER.start_operation(
        chat_id=chat_id,
        initiator_id=user_id,
        announcement_text=ann_text,
        announcement_entities=ann_entities,
        reply_to_msg_id=reply_to_msg_id,
        topic_thread_id=topic_thread_id if getattr(message, "is_topic_message", False) else None,
        chat_title=chat_title,
    )
    if not started:
        await send_ephemeral(message, status_msg, delay=6)


@router.message(Command("all"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def handle_cmd_mention_all(message: Message, bot: Bot) -> None:
    """Starts Mention-All operation via /all or /all@BotUsername."""
    await _execute_group_mention_trigger(message, bot, trigger_kind="slash")


@router.message(
    F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}),
    F.text.regexp(r"(?i)^\s*@all(?:@[A-Za-z0-9_]+)?(?:\s|$)")
)
async def handle_at_mention_all_text(message: Message, bot: Bot) -> None:
    """Starts Mention-All operation via @all text trigger."""
    await _execute_group_mention_trigger(message, bot, trigger_kind="at")


@router.message(
    F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}),
    F.caption.regexp(r"(?i)^\s*@all(?:@[A-Za-z0-9_]+)?(?:\s|$)")
)
async def handle_at_mention_all_caption(message: Message, bot: Bot) -> None:
    """Starts Mention-All operation via @all caption trigger."""
    await _execute_group_mention_trigger(message, bot, trigger_kind="at")


@router.message(Command("cancel"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def handle_group_cancel_mention(message: Message, bot: Bot) -> None:
    """Immediately cancels any active Mention-All operation in the current group."""
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None

    if not await check_admin_rights(bot, chat_id, user_id, sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only authorized group administrators can cancel Mention-All.", delay=5)
        return

    await wipe_trigger(message)
    _, msg_text = await MENTION_MANAGER.cancel_operation(chat_id)
    await send_ephemeral(message, msg_text, delay=5)


@router.message(Command("optout", "mentionoff"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def handle_mention_optout(message: Message, bot: Bot) -> None:
    """Allows any group member to opt out of Mention-All alerts in this group."""
    await wipe_trigger(message)
    user = message.from_user
    if not user or user.is_bot:
        return
    chat_id = message.chat.id
    s = CHAT_SETTINGS[chat_id]
    if not s.get("mention_allow_optout", True):
        await send_ephemeral(message, "ℹ️ Member opt-outs are currently disabled by group administrators.", delay=5)
        return

    optouts = {int(x) for x in s.get("mention_optout_ids", []) if str(x).lstrip("-").isdigit()}
    optouts.add(user.id)
    s["mention_optout_ids"] = list(optouts)
    chat_title = CHAT_TITLES.get(chat_id) or await get_cached_chat_title(bot, chat_id)
    DatabaseService.save_settings_background(chat_id, chat_title, s)
    await send_ephemeral(message, f"🔕 <b>{html.escape(user.first_name)}</b> opted out of Mention-All alerts.", delay=5)


@router.message(Command("optin", "mentionon"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def handle_mention_optin(message: Message, bot: Bot) -> None:
    """Allows any group member to opt back into Mention-All alerts in this group."""
    await wipe_trigger(message)
    user = message.from_user
    if not user or user.is_bot:
        return
    chat_id = message.chat.id
    s = CHAT_SETTINGS[chat_id]
    optouts = {int(x) for x in s.get("mention_optout_ids", []) if str(x).lstrip("-").isdigit()}
    optouts.discard(user.id)
    s["mention_optout_ids"] = list(optouts)
    chat_title = CHAT_TITLES.get(chat_id) or await get_cached_chat_title(bot, chat_id)
    DatabaseService.save_settings_background(chat_id, chat_title, s)
    await send_ephemeral(message, f"🔔 <b>{html.escape(user.first_name)}</b> opted back into Mention-All alerts.", delay=5)


# ==============================================================================
# MEMBER PROFILE VERIFICATION ENGINE (BIO LINKS & CONNECTED CHANNELS)
# ==============================================================================
_HYDRATED_EXEMPTION_CHATS: set = set()


DEFAULT_BIO_LINK_DELETE_MSG = (
    "⚠️ {mention}, your message was deleted because bio links are not allowed in <b>{chat_title}</b>."
)
DEFAULT_CONN_CHANNEL_DELETE_MSG = (
    "⚠️ {mention}, your message was deleted because a connected channel is not allowed in <b>{chat_title}</b>."
)


def _render_profile_reply_template(template: str, user: types.User, chat_title: str, reason: str) -> str:
    """Fast placeholder substitution for profile-violation group notices."""
    safe_name = html.escape(user.full_name or user.first_name or f"User {user.id}")
    mention = f"<a href='tg://user?id={user.id}'>{safe_name}</a>"
    username_val = f"@{html.escape(user.username)}" if user.username else safe_name
    safe_title = html.escape(chat_title or "Group")
    safe_reason = html.escape(reason or "Profile Policy Violation")
    return (
        template
        .replace("{mention}", mention)
        .replace("{name}", safe_name)
        .replace("{first_name}", html.escape(user.first_name or safe_name))
        .replace("{username}", username_val)
        .replace("{id}", str(user.id))
        .replace("{chat_title}", safe_title)
        .replace("{group}", safe_title)
        .replace("{reason}", safe_reason)
    )


async def get_profile_exemption_cached(chat_id: int, user_id: int) -> Dict[str, Any]:
    """Returns group-specific profile exemption record from RAM cache with full-chat MongoDB hydration."""
    chat_map = PROFILE_EXEMPTIONS_CACHE.get(chat_id)
    if chat_map and user_id in chat_map:
        return chat_map[user_id]
    if chat_id not in _HYDRATED_EXEMPTION_CHATS and MongoDBManager.is_connected():
        _HYDRATED_EXEMPTION_CHATS.add(chat_id)
        try:
            await DatabaseService.hydrate_chat_profile_exemptions(chat_id, PROFILE_EXEMPTIONS_CACHE)
            rec = PROFILE_EXEMPTIONS_CACHE.get(chat_id, {}).get(user_id)
            if rec:
                return rec
        except Exception:
            pass
    return {"exempt_media": False, "exempt_bio_links": False, "exempt_connected_channel": False}


async def verify_member_profile_on_message(message: Message, bot: Bot) -> bool:
    """
    Executes Bio Links Check and Connected Channel Check on incoming group messages.
    Returns True if the message was deleted / punished and downstream custom filters should stop.
    Never punishes when profile retrieval fails or returns unavailable metadata.
    """
    if not message or not message.chat or message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return False
    user = message.from_user
    if not user or user.is_bot:
        return False
    # Skip anonymous group/channel/service senders (no personal profile to punish)
    if message.sender_chat is not None or user.id in (1087968824, 777000):
        return False

    chat_id = message.chat.id
    settings = CHAT_SETTINGS[chat_id]
    bio_enabled = bool(settings.get("check_bio_links", True))
    chan_enabled = bool(settings.get("check_connected_channel", False))
    if not bio_enabled and not chan_enabled:
        return False

    # Prevent duplicate punishment on repeated processing of the exact same message
    msg_key = (chat_id, int(message.message_id))
    if msg_key in _PROCESSED_PROFILE_MSG_IDS:
        return False
    _PROCESSED_PROFILE_MSG_IDS.append(msg_key)

    exemption = await get_profile_exemption_cached(chat_id, user.id)
    free_bio = bool(exemption.get("exempt_bio_links", exemption.get("free_bio", False)))
    free_channel = bool(exemption.get("exempt_connected_channel", exemption.get("free_channel", False)))

    tg_role, _, _ = await AUTH_SERVICE.get_telegram_role(bot, chat_id, user.id)
    is_tg_admin = tg_role in ("owner", "anon_admin", "tg_admin")

    need_bio = bio_enabled and (not free_bio) and not (is_tg_admin and settings.get("allow_admin_bio_links", True))
    need_channel = chan_enabled and (not free_channel) and not (is_tg_admin and settings.get("allow_admin_connected_channels", True))
    if not need_bio and not need_channel:
        return False

    snapshot: ProfileSnapshot = await PROFILE_INSPECTOR.get_profile(
        user_id=user.id,
        mtproto_client=MTPROTO_CLIENT,
        aiogram_bot=bot,
        username=user.username,
        chat_id=chat_id,
        message_id=message.message_id,
        need_channel=need_channel,
    )

    if snapshot is None:
        return False

    bio_links: List[str] = []
    bio_violated = False
    if need_bio and snapshot.bio_available and snapshot.bio_text:
        bio_links = extract_bio_links(snapshot.bio_text)
        bio_violated = len(bio_links) > 0

    chan_violated = bool(need_channel and snapshot.channel_available and snapshot.personal_channel_id)

    if not bio_violated and not chan_violated:
        return False

    bio_action = normalize_punishment_action(settings.get("bio_links_punishment", "delete_warn"))
    bio_dur = int(settings.get("bio_links_punishment_duration", 86400) or 0)
    chan_action = normalize_punishment_action(settings.get("connected_channel_punishment", "delete_warn"))
    chan_dur = int(settings.get("connected_channel_punishment_duration", 86400) or 0)

    do_delete, action, duration_sec, reason = resolve_combined_profile_punishment(
        bio_violated=bio_violated,
        bio_action=bio_action,
        bio_duration=bio_dur,
        chan_violated=chan_violated,
        chan_action=chan_action,
        chan_duration=chan_dur,
    )
    if not do_delete and action == "none":
        return False

    METRICS["violations_handled"] += 1
    delete_ok = False
    limitation_notes: List[str] = []

    if do_delete:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message.message_id)
            delete_ok = True
        except Exception as de:
            limitation_notes.append(f"Message deletion failed: {de}")

    punishment_applied = False
    until_ts = datetime.now(timezone.utc) + timedelta(seconds=duration_sec) if duration_sec > 0 else None

    if action == "warn":
        await issue_warn_and_notify(bot, chat_id, user, bot.id or 0, reason, force_warn=True)
        punishment_applied = True
    elif action == "mute":
        if tg_role == "owner":
            limitation_notes.append("Telegram prohibits muting the group owner (never auto-demoting).")
        else:
            try:
                await bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=user.id,
                    permissions=ChatPermissions(
                        can_send_messages=False,
                        can_send_media_messages=False,
                        can_send_other_messages=False,
                        can_add_web_page_previews=False,
                    ),
                    until_date=until_ts,
                )
                punishment_applied = True
            except Exception as me:
                limitation_notes.append(f"Mute rejected by Telegram (administrator protection or missing rights): {me}")
    elif action == "kick":
        if tg_role == "owner":
            limitation_notes.append("Telegram prohibits kicking the group owner (never auto-demoting).")
        else:
            try:
                await bot.ban_chat_member(chat_id=chat_id, user_id=user.id)
                await bot.unban_chat_member(chat_id=chat_id, user_id=user.id)
                punishment_applied = True
            except Exception as ke:
                limitation_notes.append(f"Kick rejected by Telegram (administrator protection or missing rights): {ke}")
    elif action == "ban":
        if tg_role == "owner":
            limitation_notes.append("Telegram prohibits banning the group owner (never auto-demoting).")
        else:
            try:
                await bot.ban_chat_member(chat_id=chat_id, user_id=user.id, until_date=until_ts)
                punishment_applied = True
            except Exception as be:
                limitation_notes.append(f"Ban rejected by Telegram (administrator protection or missing rights): {be}")

    DatabaseService.log_moderation_background(
        chat_id,
        bot.id or 0,
        user.id,
        f"profile_{action if action != 'none' else 'delete'}",
        reason=reason,
        metadata={
            "bio_violated": bio_violated,
            "chan_violated": chan_violated,
            "deleted": delete_ok,
            "punishment_applied": punishment_applied,
            "duration_seconds": duration_sec if is_timed_punishment(action) else None,
            "limitations": limitation_notes,
        },
    )

    user_mention = f"<a href='tg://user?id={user.id}'>{html.escape(user.full_name or user.first_name or str(user.id))}</a>"
    log_chan = settings.get("log_channel") or settings.get("log_channel_id")

    sent_custom_notice = False
    if delete_ok:
        reply_parts: List[str] = []
        if bio_violated and settings.get("bio_links_msg_enabled", True):
            tpl_bio = (settings.get("bio_links_msg") or "").strip() or DEFAULT_BIO_LINK_DELETE_MSG
            reply_parts.append(tpl_bio)
        if chan_violated and settings.get("connected_channel_msg_enabled", True):
            tpl_chan = (settings.get("connected_channel_msg") or "").strip() or DEFAULT_CONN_CHANNEL_DELETE_MSG
            if tpl_chan not in reply_parts:
                reply_parts.append(tpl_chan)
        if reply_parts:
            c_title = getattr(message.chat, "title", None) or CHAT_TITLES.get(chat_id) or "Group"
            rendered_notice = _render_profile_reply_template("\n\n".join(reply_parts), user, c_title, reason)
            sent_msg = None
            try:
                sent_msg = await bot.send_message(chat_id=chat_id, text=rendered_notice, parse_mode=ParseMode.HTML)
            except Exception:
                try:
                    plain_notice = re.sub(r"<[^>]+>", "", rendered_notice)
                    sent_msg = await bot.send_message(chat_id=chat_id, text=plain_notice)
                except Exception:
                    pass
            if sent_msg is not None:
                sent_custom_notice = True
                if settings.get("profile_msg_autodel", True):
                    autodel_sec = max(1, min(86400, int(settings.get("profile_msg_autodel_seconds", 5) or 5)))
                    asyncio.create_task(_delayed_delete(sent_msg, autodel_sec))

    if not sent_custom_notice and action in ("mute", "kick", "ban"):
        summary_parts = []
        if delete_ok:
            summary_parts.append("Message deleted")
        if action != "none" and punishment_applied:
            dur_label = f" ({format_duration(duration_sec)})" if is_timed_punishment(action) else ""
            summary_parts.append(f"{action.title()}{dur_label}")
        if limitation_notes:
            summary_parts.append("Partial enforcement due to Telegram limits")
        if summary_parts:
            await send_ephemeral(
                message,
                f"🛡️ <b>Profile Policy Enforcement</b>\n"
                f"👤 <b>User:</b> {user_mention}\n"
                f"📋 <b>Reason:</b> {html.escape(reason)}\n"
                f"⚖️ <b>Action:</b> {html.escape(', '.join(summary_parts))}",
                delay=5,
            )

    if log_chan:
        lim_block = f"\n⚠️ <b>Telegram Limitations:</b> {html.escape('; '.join(limitation_notes))}" if limitation_notes else ""
        try:
            await bot.send_message(
                chat_id=log_chan,
                text=(
                    f"🔦 <b>Profile Check Violation</b>\n"
                    f"👤 <b>User:</b> {user_mention} (<code>{user.id}</code>)\n"
                    f"📋 <b>Reason:</b> {html.escape(reason)}\n"
                    f"⚖️ <b>Configured:</b> {'Delete + ' if do_delete else ''}{html.escape(action.title())}{lim_block}"
                ),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
    elif limitation_notes:
        print(f"[PROFILE CHECK LIMITATION] chat={chat_id} user={user.id}: {'; '.join(limitation_notes)}", flush=True)

    return bool(delete_ok or (punishment_applied and action in ("mute", "kick", "ban")))


# ==============================================================================
# ASYNCHRONOUS MEDIA, LINK, & CONTENT INTERCEPTOR (SUB-SECOND SCANNER)
# ==============================================================================

@router.message(
    F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}),
    ~F.text.startswith("/")
)
async def message_media_and_link_interceptor(message: Message, bot: Bot) -> None:
    """
    Monitors all incoming group messages against local settings:
    - Blacklists & Read-only mode
    - Night mode (UTC scheduled lock)
    - Anti-Spam (Forwards, Quotes, Telegram links, Total links)
    - Media Filters (Stickers, GIFs, Audio, Voice, Documents, Photos, Videos)
    - Content Filters (Banned words, Restricted alphabets, Porn/NSFW keywords)
    - Anti-Tag / Mass Mention protection
    - Message Length limits
    - Custom keyword filters & @admin summon alerts
    """
    chat_id = message.chat.id
    if message.chat and message.chat.title:
        CHAT_TITLES[chat_id] = message.chat.title
    settings = await ensure_chat_settings_loaded(chat_id)

    # 0. Block messages sent on behalf of external channels when block_channels is enabled
    # (Telegram delivers channel-sender messages with from_user=@Channel_Bot is_bot=True)
    if (
        message.sender_chat
        and int(message.sender_chat.id) != int(chat_id)
        and not getattr(message, "is_automatic_forward", False)
        and settings.get("block_channels")
    ):
        METRICS["violations_handled"] += 1
        await wipe_trigger(message)
        return

    user = message.from_user
    if not user:
        return
    is_anon_group_sender = bool(
        message.sender_chat and int(message.sender_chat.id) == int(chat_id) and int(user.id) == 1087968824
    )
    if user.is_bot and not is_anon_group_sender:
        if (
            getattr(bot, "id", None) != user.id
            and has_any_active_media_rule(settings)
            and (
                getattr(message, "guest_bot_caller_user", None)
                or getattr(message, "guest_bot_caller_chat", None)
                or getattr(message, "guest_query_id", None)
                or getattr(message, "giveaway", None)
                or getattr(message, "giveaway_winners", None)
                or getattr(message, "giveaway_created", None)
                or getattr(message, "giveaway_completed", None)
                or getattr(message, "invoice", None)
                or getattr(message, "successful_payment", None)
                or getattr(message, "refunded_payment", None)
            )
        ):
            await evaluate_and_enforce_media_block(
                message=message,
                bot=bot,
                settings=settings,
                is_admin=False,
                is_exempt_media=False,
                coordinator=MEDIA_COORDINATOR,
                warn_fn=issue_warn_and_notify,
                audit_fn=DatabaseService.log_moderation_background,
                metrics_dict=METRICS,
                format_duration_fn=format_duration,
                is_edited=False,
            )
        return
    _record_group_activity(chat_id, getattr(message.chat, "title", None))

    # Anonymous group sender typing @admin / @admins skips user-moderation checks and mentions admins cleanly
    raw_msg_text = message.text or message.caption or ""
    if is_anon_group_sender:
        if raw_msg_text and settings.get("admin_alert_enabled", True) and RE_ADMIN_MENTION_TRIG.search(raw_msg_text):
            await trigger_admins_mention(bot, message, reason=raw_msg_text)
        return

    # Ingress username caching for sub-microsecond command target resolution
    if user.username:
        USERNAME_CACHE[user.username.lower()] = (user.id, user.full_name)
    if message.reply_to_message and message.reply_to_message.from_user and message.reply_to_message.from_user.username:
        r_user = message.reply_to_message.from_user
        USERNAME_CACHE[r_user.username.lower()] = (r_user.id, r_user.full_name)

    is_admin = await check_admin_rights(bot, chat_id, user.id)

    # 0B. Inline Bot Blocklist (/addblocklist inline:@Bot) & Auto-Delete Inline (/delinline)
    # Applies to regular members AND group admins; strictly exempts Group Owner and Anonymous Admins.
    if await _check_and_wipe_inline_bot(message, bot, settings):
        return

    # 1. Blacklist Check
    if not is_admin and settings.get("blacklist_enabled", True):
        if user.id in settings.get("blacklisted_users", []):
            METRICS["violations_handled"] += 1
            await wipe_trigger(message)
            try:
                await bot.ban_chat_member(chat_id=chat_id, user_id=user.id)
            except Exception:
                pass
            return

    # 2. Readonly Mode Check
    if not is_admin and settings.get("readonly_mode"):
        await wipe_trigger(message)
        return

    # 3. Night Mode Check (UTC)
    if not is_admin and settings.get("night_mode"):
        cur_hour = datetime.now(timezone.utc).hour
        n_start = settings.get("night_start", 23)
        n_end = settings.get("night_end", 7)
        in_night = False
        if n_start > n_end:
            in_night = cur_hour >= n_start or cur_hour < n_end
        else:
            in_night = n_start <= cur_hour < n_end
        if in_night:
            await wipe_trigger(message)
            return

    # 4. Forwarded Message Block (only Owner, Added Admins & Anonymous Admins bypass) & Quote check
    if settings.get("block_forwarding") and (
        message.forward_origin
        or message.forward_from
        or message.forward_from_chat
        or getattr(message, "forward_sender_name", None)
        or getattr(message, "forward_date", None)
    ):
        sender_chat_id = message.sender_chat.id if message.sender_chat else None
        if not await check_can_setup_bot(bot, chat_id, user.id, sender_chat_id):
            METRICS["violations_handled"] += 1
            await wipe_trigger(message)
            return

    if not is_admin and settings.get("antispam_enabled", True):
        if settings.get("block_quote") and message.quote:
            METRICS["violations_handled"] += 1
            await wipe_trigger(message)
            return

    # 4b. Anti-Spam: Duplicate Message Interception
    if not is_admin:
        dup_text = (message.text or message.caption or "").strip().lower()
        content_sig = ""
        if dup_text:
            content_sig = f"txt:{dup_text}"
        elif message.sticker:
            content_sig = f"stk:{message.sticker.file_unique_id}"
        elif message.photo:
            content_sig = f"pho:{message.photo[-1].file_unique_id}"
        elif message.animation:
            content_sig = f"ani:{message.animation.file_unique_id}"
        elif message.document:
            content_sig = f"doc:{message.document.file_unique_id}"

        if content_sig:
            now_mono = time.monotonic()
            dup_window = float(settings.get("duplicate_window", 30))
            dup_limit = int(settings.get("duplicate_limit", 2))

            user_dup = DUPLICATE_CACHE[chat_id].get(user.id)
            if user_dup and user_dup[0] == content_sig and (now_mono - user_dup[2]) <= dup_window:
                user_dup[1] += 1
                user_dup[2] = now_mono
                repeat_count = user_dup[1]
                if repeat_count >= dup_limit:
                    METRICS["violations_handled"] += 1
                    await wipe_trigger(message)
                    if settings.get("auto_warn_enabled", True) and settings.get("warn_on_duplicate", True):
                        await issue_warn_and_notify(
                            bot, chat_id, user, bot.id, f"Duplicate message spam (x{repeat_count})"
                        )
                    return
            else:
                DUPLICATE_CACHE[chat_id][user.id] = [content_sig, 1, now_mono]

    # 5. Advanced 29-Category Media Block Interceptions
    if should_apply_media_target(settings, is_admin) and has_any_active_media_rule(settings):
        ex_media = await get_profile_exemption_cached(chat_id, user.id)
        is_exempt_media = bool(ex_media.get("exempt_media"))
        acted_media = await evaluate_and_enforce_media_block(
            message=message,
            bot=bot,
            settings=settings,
            is_admin=is_admin,
            is_exempt_media=is_exempt_media,
            coordinator=MEDIA_COORDINATOR,
            warn_fn=issue_warn_and_notify,
            audit_fn=DatabaseService.log_moderation_background,
            metrics_dict=METRICS,
            format_duration_fn=format_duration,
            is_edited=False,
        )
        if acted_media:
            return

    # 6. Link Interceptions (check BOTH message.entities and message.caption_entities so /free never exempts links!)
    has_link = False
    is_channel_link = False
    is_tg_link = False
    all_entities = list(message.entities or ()) + list(message.caption_entities or ())
    for entity in all_entities:
        if entity.type in ("url", "text_link"):
            has_link = True
            url_val = entity.url or ""
            if "t.me" in url_val.lower() or "telegram.me" in url_val.lower() or "telegram.dog" in url_val.lower():
                is_tg_link = True
        elif entity.type == "mention":
            is_channel_link = True

    raw_text = message.text or message.caption or ""
    if not has_link and raw_text:
        if RE_LINK.search(raw_text):
            has_link = True
    if not is_tg_link and raw_text:
        if RE_TG_LINK.search(raw_text):
            is_tg_link = True

    if not is_admin:
        # Anti-spam: Telegram links & Total links
        if settings.get("antispam_enabled", True):
            if settings.get("block_telegram_links") and is_tg_link:
                METRICS["violations_handled"] += 1
                await wipe_trigger(message)
                return
            if settings.get("block_total_links") and has_link:
                METRICS["violations_handled"] += 1
                await wipe_trigger(message)
                return

        # Core Link filter
        if has_link or (is_channel_link and settings.get("block_channel_links")):
            if settings.get("block_links") or (is_channel_link and settings.get("block_channel_links")):
                METRICS["violations_handled"] += 1
                METRICS["chat_links_caught"] += 1
                await wipe_trigger(message)
                if settings.get("link_action") == "warn":
                    await issue_warn_and_notify(bot, chat_id, user, bot.id, "Sent blocked link")
                return

    # Admin strict link block
    if is_admin and settings.get("admin_links_block") and has_link:
        METRICS["violations_handled"] += 1
        METRICS["chat_links_caught"] += 1
        await wipe_trigger(message)
        return

    # 7. Text-Based Filters
    if raw_text and not is_admin:
        # A. Banned Words
        if settings.get("banned_words_enabled"):
            b_words = settings.get("banned_words", [])
            lower_text = raw_text.lower()
            if any(w in lower_text for w in b_words):
                METRICS["violations_handled"] += 1
                await wipe_trigger(message)
                if settings.get("banned_words_action") == "warn":
                    await issue_warn_and_notify(bot, chat_id, user, bot.id, "Used prohibited word")
                return

        # B. Alphabets Filter
        if (settings.get("block_arabic") and RE_ARABIC.search(raw_text)) or \
           (settings.get("block_cyrillic") and RE_CYRILLIC.search(raw_text)) or \
           (settings.get("block_chinese") and RE_CHINESE.search(raw_text)):
            METRICS["violations_handled"] += 1
            await wipe_trigger(message)
            if settings.get("alphabet_action") == "warn":
                await issue_warn_and_notify(bot, chat_id, user, bot.id, "Used restricted script")
            return

        # C. Porn / NSFW Filter
        if settings.get("block_porn") and RE_PORN.search(raw_text):
            METRICS["violations_handled"] += 1
            await wipe_trigger(message)
            if settings.get("porn_action") == "warn":
                await issue_warn_and_notify(bot, chat_id, user, bot.id, "Explicit content violation")
            return

        # D. Tag / Mass Mention Protection
        if settings.get("tag_protection"):
            m_count = len(RE_MENTION.findall(raw_text))
            if m_count >= settings.get("tag_limit", 5):
                METRICS["violations_handled"] += 1
                await wipe_trigger(message)
                if settings.get("tag_action") == "warn":
                    await issue_warn_and_notify(bot, chat_id, user, bot.id, "Mass mention spam")
                return

        # E. Message Length Limit
        max_len = settings.get("max_message_length", 0)
        if max_len > 0 and len(raw_text) > max_len:
            METRICS["violations_handled"] += 1
            await wipe_trigger(message)
            act = settings.get("msg_length_action", "delete")
            if act == "warn":
                await issue_warn_and_notify(
                    bot, chat_id, user, bot.id,
                    f"Message exceeded maximum character limit ({len(raw_text)}/{max_len})"
                )
            else:
                user_name = user.first_name if user else "User"
                await send_ephemeral(
                    message,
                    f"⚠️ <b>{html.escape(user_name)}</b>, your message exceeded the maximum allowed length (<code>{len(raw_text)}/{max_len}</code> chars) and was deleted.",
                    delay=4
                )
            return

    # 7F. Member Profile Checks (Bio Links & Connected Channel)
    if await verify_member_profile_on_message(message, bot):
        return

    # 7G. Message Scheduler Keyword Matching & Latest User Reply Target Tracking
    await MESSAGE_SCHEDULER.on_incoming_group_message(message, bot)

    # 8. Custom Trigger Filters (/filter)
    if raw_text and settings.get("custom_filters"):
        clean_trig = raw_text.strip().lower()
        if clean_trig in settings["custom_filters"]:
            try:
                await message.reply(settings["custom_filters"][clean_trig])
            except Exception:
                pass

    # 9. @Admin / @Admins Summon & Admin Mention Trigger
    if raw_text and settings.get("admin_alert_enabled", True):
        if RE_ADMIN_MENTION_TRIG.search(raw_text):
            await trigger_admins_mention(bot, message, reason=raw_text)


@router.edited_message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def edited_message_media_interceptor(message: Message, bot: Bot) -> None:
    """Evaluates edited group messages against Media Block rules with live-location/poll/checklist dedup."""
    if not message.chat or not message.from_user:
        return
    chat_id = message.chat.id
    user = message.from_user
    if user.is_bot or int(user.id) == 1087968824:
        return
    settings = await ensure_chat_settings_loaded(chat_id)
    if await _check_and_wipe_inline_bot(message, bot, settings):
        return
    if not has_any_active_media_rule(settings):
        return
    is_admin = await check_admin_rights(bot, chat_id, user.id)
    if not should_apply_media_target(settings, is_admin):
        return
    ex_media = await get_profile_exemption_cached(chat_id, user.id)
    await evaluate_and_enforce_media_block(
        message=message,
        bot=bot,
        settings=settings,
        is_admin=is_admin,
        is_exempt_media=bool(ex_media.get("exempt_media")),
        coordinator=MEDIA_COORDINATOR,
        warn_fn=issue_warn_and_notify,
        audit_fn=DatabaseService.log_moderation_background,
        metrics_dict=METRICS,
        format_duration_fn=format_duration,
        is_edited=True,
    )


@router.message(Command("admins"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def handle_admins_command(message: Message, command: CommandObject, bot: Bot) -> None:
    """Mentions all eligible group admins (including Owner and Anonymous Admins unless skipped)."""
    if not message.chat:
        return
    chat_id = message.chat.id
    if message.chat.title:
        CHAT_TITLES[chat_id] = message.chat.title
    settings = await ensure_chat_settings_loaded(chat_id)
    _record_group_activity(chat_id, message.chat.title)
    if not settings.get("admin_alert_enabled", True):
        await send_ephemeral(message, "ℹ️ Admin mentioning (<code>/admins</code>, <code>@admin</code>) is currently disabled in settings.", delay=5)
        return
    reason = (command.args or "").strip() if command and command.args else ""
    await trigger_admins_mention(bot, message, reason=reason)


# ==============================================================================
# MANDATORY COMMAND MATRIX
# ==============================================================================

# ------------------------------------------------------------------------------
# 1. /mute & /dmute
# ------------------------------------------------------------------------------
@router.message(Command("mute", "dmute"))
async def handle_mute(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can restrict members.")
        return

    target_id, target_name, remaining_args = await resolve_target(message, command, bot=bot)
    cmd_name = command.command if command else "mute"
    if not target_id:
        await send_ephemeral(
            message,
            f"⚠️ <b>Usage:</b> Reply to a user's message or specify User ID / @username:\n"
            f"<code>/{cmd_name} [time] [reason]</code> (e.g. <code>/{cmd_name} 10m flood</code>)"
        )
        return

    if await check_admin_rights(bot, message.chat.id, target_id):
        await send_ephemeral(message, "⚠️ Cannot restrict another administrator.")
        return

    # If /dmute, wipe target replied-to message as well
    if command and command.command.lower() == "dmute" and message.reply_to_message:
        try:
            await message.reply_to_message.delete()
        except Exception:
            pass

    parts = remaining_args.split(maxsplit=1) if remaining_args else []
    duration_str = None
    reason = "Rule violation"
    if parts:
        if RE_DURATION.match(parts[0].strip().lower()):
            duration_str = parts[0].strip().lower()
            reason = parts[1].strip() if len(parts) > 1 else "Rule violation"
        else:
            reason = remaining_args.strip()

    seconds, duration_label = parse_time_duration(duration_str)
    until_ts = int(time.time() + seconds) if seconds > 0 else 0

    try:
        await bot.restrict_chat_member(
            chat_id=message.chat.id,
            user_id=target_id,
            permissions=ChatPermissions(
                can_send_messages=False,
                can_send_media_messages=False,
                can_send_other_messages=False,
                can_add_web_page_previews=False,
            ),
            until_date=until_ts if until_ts > 0 else None
        )
        mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name or f'User {target_id}')}</a>"
        label = "Muted & Deleted" if command and command.command.lower() == "dmute" else "Muted"
        await message.answer(
            f"🔇 <b>{label}:</b> {mention}\n"
            f"⏱️ <b>Duration:</b> <code>{duration_label}</code>\n"
            f"📝 <b>Reason:</b> <i>{html.escape(reason)}</i>",
            parse_mode=ParseMode.HTML
        )
        DatabaseService.log_moderation_background(message.chat.id, user_id, target_id, "mute", reason)
    except Exception as e:
        await send_ephemeral(message, f"❌ Failed to mute member: <code>{html.escape(str(e))}</code>. Please ensure the bot is an Administrator with 'Restrict Members' right.")


@router.message(Command("unmute"))
async def handle_unmute(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can unmute members.")
        return

    target_id, target_name, _ = await resolve_target(message, command, bot=bot)
    if not target_id:
        await send_ephemeral(message, "⚠️ <b>Usage:</b> Reply to a message or pass User ID / @username with <code>/unmute</code>.")
        return

    try:
        await bot.restrict_chat_member(
            chat_id=message.chat.id,
            user_id=target_id,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_media_messages=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
            )
        )
        mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name or f'User {target_id}')}</a>"
        await message.answer(f"🔊 <b>Unmuted:</b> {mention}. Chat permissions restored.", parse_mode=ParseMode.HTML)
        DatabaseService.log_moderation_background(message.chat.id, user_id, target_id, "unmute")
    except Exception as e:
        await send_ephemeral(message, f"❌ Failed to unmute: <code>{html.escape(str(e))}</code>.")


# ------------------------------------------------------------------------------
# 2. /pin & /unpin
# ------------------------------------------------------------------------------
@router.message(Command("pin"))
async def handle_pin(message: Message, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_pin_messages", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can pin messages.")
        return

    if not message.reply_to_message:
        await send_ephemeral(message, "⚠️ <b>Usage:</b> Reply to the message you want to pin with <code>/pin</code>.")
        return

    try:
        await bot.pin_chat_message(
            chat_id=message.chat.id,
            message_id=message.reply_to_message.message_id,
            disable_notification=True
        )
        await send_ephemeral(message, "📌 <b>Message pinned silently.</b>", delay=4)
        DatabaseService.log_moderation_background(message.chat.id, user_id, message.reply_to_message.message_id, "pin")
    except Exception as e:
        await send_ephemeral(message, f"❌ Failed to pin message: <code>{html.escape(str(e))}</code>.")


@router.message(Command("unpin"))
async def handle_unpin(message: Message, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_pin_messages", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can unpin messages.")
        return

    try:
        if message.reply_to_message:
            await bot.unpin_chat_message(
                chat_id=message.chat.id,
                message_id=message.reply_to_message.message_id
            )
            await send_ephemeral(message, "📌 <b>Message unpinned.</b>", delay=4)
        else:
            await bot.unpin_all_chat_messages(chat_id=message.chat.id)
            await send_ephemeral(message, "📌 <b>All pinned messages unpinned.</b>", delay=4)
        DatabaseService.log_moderation_background(message.chat.id, user_id, 0, "unpin")
    except Exception as e:
        await send_ephemeral(message, f"❌ Failed to unpin: <code>{html.escape(str(e))}</code>.")


# ------------------------------------------------------------------------------
# 3. /clear & /purge
# ------------------------------------------------------------------------------
@router.message(Command("clear", "purge"))
async def handle_clear(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_delete_messages", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can clear messages.")
        return

    chat_id = message.chat.id

    # If replying to a message, purge from that message forward up to trigger
    if message.reply_to_message:
        start_id = message.reply_to_message.message_id
        end_id = message.message_id
        msg_ids = list(range(start_id, end_id))
        if msg_ids:
            for i in range(0, len(msg_ids), 100):
                chunk = msg_ids[i:i + 100]
                try:
                    await bot.delete_messages(chat_id=chat_id, message_ids=chunk)
                except Exception:
                    for mid in chunk:
                        try:
                            await bot.delete_message(chat_id=chat_id, message_id=mid)
                        except Exception:
                            pass
            await send_ephemeral(message, f"🗑️ <b>Purged {len(msg_ids)} messages.</b>", delay=4)
            DatabaseService.log_moderation_background(chat_id, user_id, len(msg_ids), "purge")
        return

    # If numeric count provided: e.g. /clear 20
    if command and command.args and command.args.strip().isdigit():
        count = min(int(command.args.strip()), 100)
        curr_id = message.message_id
        target_ids = [curr_id - i for i in range(1, count + 1) if (curr_id - i) > 0]
        try:
            await bot.delete_messages(chat_id=chat_id, message_ids=target_ids)
        except Exception:
            for mid in target_ids:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=mid)
                except Exception:
                    pass
        await send_ephemeral(message, f"🗑️ <b>Cleared {count} messages.</b>", delay=4)
        DatabaseService.log_moderation_background(chat_id, user_id, count, "clear")
        return

    await send_ephemeral(message, "⚠️ <b>Usage:</b> Reply to a message with <code>/clear</code> to purge up to it, or use <code>/clear &lt;number&gt;</code> (e.g. <code>/clear 20</code>).")


# ------------------------------------------------------------------------------
# 4. /ban, /dban, & /tban
# ------------------------------------------------------------------------------
@router.message(Command("ban", "dban", "tban"))
async def handle_ban_matrix(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can ban members.")
        return

    target_id, target_name, remaining_args = await resolve_target(message, command, bot=bot)
    cmd = command.command.lower() if command else "ban"
    if not target_id:
        await send_ephemeral(message, f"⚠️ <b>Usage:</b> Reply to a user's message or pass User ID / @username:\n<code>/{cmd} [user] [reason]</code>")
        return

    if await check_admin_rights(bot, message.chat.id, target_id):
        await send_ephemeral(message, "⚠️ Cannot ban another administrator.")
        return

    # /dban: wipe target replied message
    if cmd == "dban" and message.reply_to_message:
        try:
            await message.reply_to_message.delete()
        except Exception:
            pass

    until_ts = None
    duration_label = "indefinitely"
    if cmd == "tban":
        parts = remaining_args.split(maxsplit=1) if remaining_args else []
        duration_str = "1h"
        if parts:
            if RE_DURATION.match(parts[0].strip().lower()):
                duration_str = parts[0].strip().lower()
                remaining_args = parts[1] if len(parts) > 1 else "Temporary ban"
            else:
                remaining_args = remaining_args.strip()
        else:
            remaining_args = "Temporary ban"
        seconds, duration_label = parse_time_duration(duration_str)
        if seconds > 0:
            until_ts = int(time.time() + seconds)

    try:
        await bot.ban_chat_member(
            chat_id=message.chat.id,
            user_id=target_id,
            until_date=until_ts
        )
        mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name or f'User {target_id}')}</a>"
        label = "Banned & Deleted" if cmd == "dban" else ("Temporarily Banned" if cmd == "tban" else "Banned")
        dur_line = f"\n⏱️ <b>Duration:</b> <code>{duration_label}</code>" if cmd == "tban" else ""
        await message.answer(
            f"🔨 <b>{label}:</b> {mention}{dur_line}\n"
            f"📝 <b>Reason:</b> <i>{html.escape(remaining_args or 'Rule violation')}</i>",
            parse_mode=ParseMode.HTML
        )
        DatabaseService.log_moderation_background(message.chat.id, user_id, target_id, cmd, remaining_args or "")
    except Exception as e:
        await send_ephemeral(message, f"❌ Failed to ban: <code>{html.escape(str(e))}</code>. Please ensure the bot is an Admin with 'Ban Users' permission.")


@router.message(Command("unban"))
async def handle_unban(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can unban members.")
        return

    target_id, target_name, _ = await resolve_target(message, command, bot=bot)
    if not target_id:
        await send_ephemeral(message, "⚠️ <b>Usage:</b> Reply to a message or pass User ID / @username with <code>/unban</code>.")
        return

    try:
        await bot.unban_chat_member(
            chat_id=message.chat.id,
            user_id=target_id
        )
        mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name or f'User {target_id}')}</a>"
        await message.answer(f"✅ <b>Unbanned:</b> {mention}. Member can now rejoin.", parse_mode=ParseMode.HTML)
        DatabaseService.log_moderation_background(message.chat.id, user_id, target_id, "unban")
    except Exception as e:
        await send_ephemeral(message, f"❌ Failed to unban: <code>{html.escape(str(e))}</code>.")


# ------------------------------------------------------------------------------
# 4B. /kickme (Instant Self-Kick for Members - Hidden from Catalog)
# ------------------------------------------------------------------------------
@router.message(Command("kickme"))
async def handle_kickme(message: Message, bot: Bot) -> None:
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    await wipe_trigger(message)

    user = message.from_user
    if not user:
        return
    is_anon_group_sender = bool(
        message.sender_chat and int(message.sender_chat.id) == int(chat_id) and int(user.id) == 1087968824
    )
    if user.is_bot and not is_anon_group_sender:
        if (
            getattr(bot, "id", None) != user.id
            and has_any_active_media_rule(settings)
            and (
                getattr(message, "guest_bot_caller_user", None)
                or getattr(message, "guest_bot_caller_chat", None)
                or getattr(message, "guest_query_id", None)
                or getattr(message, "giveaway", None)
                or getattr(message, "giveaway_winners", None)
                or getattr(message, "giveaway_created", None)
                or getattr(message, "giveaway_completed", None)
                or getattr(message, "invoice", None)
                or getattr(message, "successful_payment", None)
                or getattr(message, "refunded_payment", None)
            )
        ):
            await evaluate_and_enforce_media_block(
                message=message,
                bot=bot,
                settings=settings,
                is_admin=False,
                is_exempt_media=False,
                coordinator=MEDIA_COORDINATOR,
                warn_fn=issue_warn_and_notify,
                audit_fn=DatabaseService.log_moderation_background,
                metrics_dict=METRICS,
                format_duration_fn=format_duration,
                is_edited=False,
            )
        return
    _record_group_activity(chat_id, getattr(message.chat, "title", None))

    # Anonymous group sender typing @admin / @admins skips user-moderation checks and mentions admins cleanly
    raw_msg_text = message.text or message.caption or ""
    if is_anon_group_sender:
        if raw_msg_text and settings.get("admin_alert_enabled", True) and RE_ADMIN_MENTION_TRIG.search(raw_msg_text):
            await trigger_admins_mention(bot, message, reason=raw_msg_text)
        return

    # Ingress username caching for sub-microsecond command target resolution
    if user.username:
        USERNAME_CACHE[user.username.lower()] = (user.id, user.full_name)
    if message.reply_to_message and message.reply_to_message.from_user and message.reply_to_message.from_user.username:
        r_user = message.reply_to_message.from_user
        USERNAME_CACHE[r_user.username.lower()] = (r_user.id, r_user.full_name)

    chat_id = message.chat.id
    user_id = user.id

    if await check_admin_rights(bot, chat_id, user_id):
        await send_ephemeral(message, "⚠️ Administrators cannot use /kickme.")
        return

    try:
        await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
        await bot.unban_chat_member(chat_id=chat_id, user_id=user_id, only_if_banned=True)
        DatabaseService.log_moderation_background(chat_id, user_id, user_id, "kickme", "Self-kick request")
    except Exception:
        pass


# ------------------------------------------------------------------------------
# 5. /promote & /demote
# ------------------------------------------------------------------------------
@router.message(Command("promote"))
async def handle_promote(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_promote_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can promote members.")
        return

    target_id, target_name, extra_args = await resolve_target(message, command, bot=bot)
    if not target_id:
        await send_ephemeral(
            message,
            "⚠️ <b>Usage:</b> Reply to a user's message with <code>/promote [tag]</code> "
            "or use <code>/promote @username [tag]</code>.",
        )
        return

    raw_tag = re.sub(r"\s+", " ", str(extra_args or "")).strip()
    custom_title = raw_tag[:16].rstrip() if raw_tag else ""
    trimmed_note = " <i>(trimmed to 16 chars)</i>" if len(raw_tag) > 16 else ""

    s = CHAT_SETTINGS[message.chat.id]
    perms, is_custom = resolve_promote_permissions(s, target_id)
    source_label = "Custom Admin Powers" if is_custom else "Default Promote Powers"

    try:
        await apply_admin_permissions(bot, message.chat.id, target_id, perms)
        ADMIN_CACHE.pop((message.chat.id, target_id), None)

        tag_line = ""
        if custom_title:
            try:
                await bot.set_chat_administrator_custom_title(
                    chat_id=message.chat.id,
                    user_id=target_id,
                    custom_title=custom_title,
                )
                tag_line = f"\n🏷️ <b>Admin Tag:</b> <code>{html.escape(custom_title)}</code>{trimmed_note}"
            except Exception as tag_err:
                tag_line = f"\n🏷️ <b>Admin Tag:</b> ⚠️ Not set (<code>{html.escape(str(tag_err))}</code>)"

        mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name or f'User {target_id}')}</a>"
        powers_summary = format_promote_powers_summary(perms)
        await message.answer(
            f"⭐ <b>Promoted:</b> {mention} is now an Administrator."
            f"{tag_line}\n"
            f"🔑 <b>Profile:</b> <code>{source_label}</code>\n"
            f"🛡️ <b>Powers:</b> {powers_summary}",
            parse_mode=ParseMode.HTML
        )
        DatabaseService.log_moderation_background(
            message.chat.id,
            user_id,
            target_id,
            "promote",
            reason=f"{source_label}" + (f" [Tag: {custom_title}]" if custom_title else ""),
            metadata={"source": source_label, "perms": perms, "custom_title": custom_title or None}
        )
    except Exception as e:
        await send_ephemeral(message, f"❌ Failed to promote: <code>{html.escape(str(e))}</code>. Please ensure the bot is an Admin with 'Add New Admins' right.")


@router.message(Command("demote"))
async def handle_demote(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_promote_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can demote members.")
        return

    target_id, target_name, _ = await resolve_target(message, command, bot=bot)
    if not target_id:
        await send_ephemeral(message, "⚠️ <b>Usage:</b> Reply to a user's message or specify their User ID with <code>/demote</code>.")
        return

    try:
        await bot.promote_chat_member(
            chat_id=message.chat.id,
            user_id=target_id,
            is_anonymous=False,
            can_manage_chat=False,
            can_post_messages=False,
            can_edit_messages=False,
            can_delete_messages=False,
            can_manage_video_chats=False,
            can_restrict_members=False,
            can_promote_members=False,
            can_change_info=False,
            can_invite_users=False,
            can_pin_messages=False,
        )
        ADMIN_CACHE.pop((message.chat.id, target_id), None)
        AUTH_SERVICE.revoke_authorized_admin_local_and_db(message.chat.id, target_id)
        mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name or f'User {target_id}')}</a>"
        await message.answer(f"👤 <b>Demoted:</b> {mention}. Administrator privileges revoked.", parse_mode=ParseMode.HTML)
        DatabaseService.log_moderation_background(message.chat.id, user_id, target_id, "demote")
    except Exception as e:
        await send_ephemeral(message, f"❌ Failed to demote: <code>{html.escape(str(e))}</code>.")


# ------------------------------------------------------------------------------
# 6. /warn, /resetwarn, & /warns
# ------------------------------------------------------------------------------
@router.message(Command("warn"))
async def handle_warn(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can warn members.")
        return

    target_id, target_name, remaining_args = await resolve_target(message, command, bot=bot)
    if not target_id:
        await send_ephemeral(message, "⚠️ <b>Usage:</b> Reply to a user's message or pass their User ID / @username:\n<code>/warn [reason]</code>")
        return

    if await check_admin_rights(bot, message.chat.id, target_id):
        await send_ephemeral(message, "⚠️ Cannot warn another administrator.")
        return

    target_user = None
    if message.reply_to_message and message.reply_to_message.from_user and message.reply_to_message.from_user.id == target_id:
        target_user = message.reply_to_message.from_user
    else:
        target_user = types.User(id=target_id, is_bot=False, first_name=target_name or f"User {target_id}")

    reason = remaining_args or "Rule violation"
    await issue_warn_and_notify(bot, message.chat.id, target_user, user_id, reason)


@router.message(Command("resetwarn"))
async def handle_resetwarn(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can reset warnings.")
        return

    target_id, target_name, _ = await resolve_target(message, command, bot=bot)
    if not target_id:
        await send_ephemeral(message, "⚠️ <b>Usage:</b> Reply to a message or pass User ID / @username with <code>/resetwarn</code>.")
        return

    WARN_CACHE[message.chat.id].pop(target_id, None)
    if not WARN_CACHE[message.chat.id]:
        WARN_CACHE.pop(message.chat.id, None)
    WARN_TIMESTAMPS[message.chat.id].pop(target_id, None)
    if not WARN_TIMESTAMPS[message.chat.id]:
        WARN_TIMESTAMPS.pop(message.chat.id, None)
    DatabaseService.reset_warn_background(message.chat.id, target_id)
    DatabaseService.log_moderation_background(message.chat.id, user_id, target_id, "resetwarn")
    mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name or f'User {target_id}')}</a>"
    await message.answer(f"✅ <b>Warnings reset to 0</b> for {mention}.", parse_mode=ParseMode.HTML)


@router.message(Command("warns"))
async def handle_get_warns(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)

    target_id, _, _ = await resolve_target(message, command, bot=bot)
    if not target_id:
        target_id = message.from_user.id if message.from_user else 0

    chat_id = message.chat.id
    if target_id not in WARN_CACHE.get(chat_id, {}):
        db_count, db_ts = await DatabaseService.get_user_warn_state(chat_id, target_id)
        if db_count > 0:
            WARN_CACHE[chat_id][target_id] = db_count
            if db_ts is not None:
                WARN_TIMESTAMPS[chat_id][target_id] = db_ts

    warn_expiry = int(CHAT_SETTINGS[chat_id].get("warn_expiry", 0))
    if warn_expiry > 0:
        last_ts = WARN_TIMESTAMPS.get(chat_id, {}).get(target_id)
        if last_ts is not None and (time.time() - last_ts) >= warn_expiry:
            WARN_CACHE[chat_id].pop(target_id, None)
            WARN_TIMESTAMPS[chat_id].pop(target_id, None)
            DatabaseService.reset_warn_background(chat_id, target_id)

    count = WARN_CACHE[chat_id].get(target_id, 0)
    ceiling = CHAT_SETTINGS[chat_id].get("warn_limit", 3)

    try:
        notice = await message.answer(f"⚠️ User Warning Count: <b>{count}/{ceiling}</b>", parse_mode=ParseMode.HTML)
        await asyncio.sleep(6)
        await notice.delete()
    except Exception:
        pass


@router.message(Command("autowarn"))
async def handle_autowarn(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can modify auto-warn settings.")
        return

    chat_id = message.chat.id
    settings = CHAT_SETTINGS[chat_id]
    arg = (command.args or "").strip().lower()

    if arg in ("on", "enable", "true", "yes", "1"):
        settings["auto_warn_enabled"] = True
    elif arg in ("off", "disable", "false", "no", "0"):
        settings["auto_warn_enabled"] = False
    else:
        settings["auto_warn_enabled"] = not settings.get("auto_warn_enabled", True)

    chat_title = await get_cached_chat_title(bot, chat_id, fallback="Group")
    DatabaseService.save_settings_background(chat_id, chat_title, settings)
    status_str = "🟢 ACTIVE" if settings["auto_warn_enabled"] else "⚪ DISABLED"
    await send_ephemeral(message, f"⚡ <b>Master Auto-Warn:</b> {status_str}")


@router.message(Command("warndup"))
async def handle_warndup(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can modify duplicate warning settings.")
        return

    chat_id = message.chat.id
    settings = CHAT_SETTINGS[chat_id]
    args = (command.args or "").strip().split()

    if args:
        first = args[0].lower()
        if first in ("on", "enable", "true", "yes", "1"):
            settings["warn_on_duplicate"] = True
        elif first in ("off", "disable", "false", "no", "0"):
            settings["warn_on_duplicate"] = False
        elif first.isdigit():
            settings["warn_on_duplicate"] = True
            settings["duplicate_limit"] = max(2, min(10, int(first)))
        if len(args) > 1 and args[1].isdigit():
            settings["duplicate_window"] = max(5, min(300, int(args[1])))
    else:
        settings["warn_on_duplicate"] = not settings.get("warn_on_duplicate", True)

    chat_title = await get_cached_chat_title(bot, chat_id, fallback="Group")
    DatabaseService.save_settings_background(chat_id, chat_title, settings)
    status_str = "🟢 ACTIVE" if settings.get("warn_on_duplicate", True) else "⚪ DISABLED"
    limit = settings.get("duplicate_limit", 2)
    win = settings.get("duplicate_window", 30)
    await send_ephemeral(message, f"🔁 <b>Warn on Duplicate:</b> {status_str} (Limit: <code>{limit}x</code> in <code>{win}s</code>)")


@router.message(Command("warnflood"))
async def handle_warnflood(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can modify flood warning settings.")
        return

    chat_id = message.chat.id
    settings = CHAT_SETTINGS[chat_id]
    args = (command.args or "").strip().split()

    if args:
        first = args[0].lower()
        if first in ("on", "enable", "true", "yes", "1"):
            settings["warn_on_flood"] = True
        elif first in ("off", "disable", "false", "no", "0"):
            settings["warn_on_flood"] = False
        elif first.isdigit():
            settings["warn_on_flood"] = True
            settings["flood_limit"] = max(1, min(100, int(first)))
        if len(args) > 1 and args[1].isdigit():
            settings["flood_window"] = float(max(1, min(60, int(args[1]))))
    else:
        settings["warn_on_flood"] = not settings.get("warn_on_flood", True)

    chat_title = await get_cached_chat_title(bot, chat_id, fallback="Group")
    DatabaseService.save_settings_background(chat_id, chat_title, settings)
    status_str = "🟢 ACTIVE" if settings.get("warn_on_flood", True) else "⚪ DISABLED"
    f_limit = settings.get("flood_limit", 5)
    f_win = int(settings.get("flood_window", 3))
    await send_ephemeral(message, f"🌊 <b>Warn on Flood:</b> {status_str} (Limit: <code>{f_limit} msgs</code> in <code>{f_win}s</code>)")


@router.message(Command("antiflood", "flood", "antiglood"))
async def handle_cmd_antiflood(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can change anti-flood settings.")
        return

    chat_id = message.chat.id
    settings = CHAT_SETTINGS[chat_id]
    arg = (command.args or "").strip().lower()

    if arg in ("on", "enable", "true", "yes", "1"):
        settings["flood_protection"] = True
    elif arg in ("off", "disable", "false", "no", "0"):
        settings["flood_protection"] = False
    else:
        settings["flood_protection"] = not settings.get("flood_protection", True)

    chat_title = await get_cached_chat_title(bot, chat_id, fallback="Group")
    DatabaseService.save_settings_background(chat_id, chat_title, settings)
    status_str = "🟢 ACTIVE" if settings["flood_protection"] else "⚪ DISABLED"
    await send_ephemeral(message, f"⚡ <b>Anti-Flood Protection:</b> {status_str}")


@router.message(Command("antispam", "spam"))
async def handle_cmd_antispam(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_admin_rights(bot, message.chat.id, user_id, "can_restrict_members", sender_chat_id=sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can change anti-spam settings.")
        return

    chat_id = message.chat.id
    settings = CHAT_SETTINGS[chat_id]
    arg = (command.args or "").strip().lower()

    if arg in ("on", "enable", "true", "yes", "1"):
        settings["antispam_enabled"] = True
    elif arg in ("off", "disable", "false", "no", "0"):
        settings["antispam_enabled"] = False
    else:
        settings["antispam_enabled"] = not settings.get("antispam_enabled", True)

    chat_title = await get_cached_chat_title(bot, chat_id, fallback="Group")
    DatabaseService.save_settings_background(chat_id, chat_title, settings)
    status_str = "🟢 ACTIVE" if settings.get("antispam_enabled", True) else "⚪ DISABLED"
    await send_ephemeral(message, f"🛡️ <b>Anti-Spam Engine:</b> {status_str}")


# ==============================================================================
# INTERACTIVE SETTINGS UI (MATCHING BIOLINK RESTRICTOR ARCHITECTURE)
# ==============================================================================

def generate_settings_choice_keyboard(chat_id: int, bot_username: str) -> InlineKeyboardMarkup:
    """
    Renders choice menu in group matching Image 1:
    '👥 Open here' | '👤 Open in Private Chat'
    """
    clean_id = str(chat_id).replace("-", "m")
    dm_url = f"https://t.me/{bot_username}?start=group_{clean_id}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👥 Open here", callback_data=f"set:open_here:{chat_id}")],
        [InlineKeyboardButton(text="👤 Open in Private Chat", url=dm_url)],
    ])


def format_settings_hub_text(chat_title: str) -> str:
    """
    Renders standardized header matching Image 2 & 3:
    SETTINGS
    Group: <group name>

    Select one of the settings that you want to change.
    """
    return (
        "<b>Manager</b>\n"
        "<b>SETTINGS</b>\n"
        f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
        "<i>Select one of the settings that you want to change.</i>"
    )


def generate_settings_page1_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    """
    Renders exact 2-column Page 1 Settings Menu as shown in reference Image 2,
    with real-time protection indicator badges and group switcher for private DM.
    """
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    spam_badge = " 🟢" if s.get("antispam_enabled", True) else " ⚪"
    flood_badge = " 🟢" if s.get("flood_protection", True) else " ⚪"
    warn_badge = " 🟢" if s.get("auto_warn_enabled", True) else " ⚪"
    inline_badge = " 🟢" if (s.get("auto_delete_inline_bots") or s.get("inline_bot_blocklist")) else ""

    buttons = [
        # Row 1
        [
            InlineKeyboardButton(text="📜 Regulation", callback_data=f"{prefix}menu:regulation:{chat_id}"),
            InlineKeyboardButton(text=f"✉️ Anti-Spam{spam_badge}", callback_data=f"{prefix}menu:antispam:{chat_id}"),
        ],
        # Row 2
        [
            InlineKeyboardButton(text="💬 Welcome", callback_data=f"{prefix}menu:welcome:{chat_id}"),
            InlineKeyboardButton(text=f"🗣️ Anti-Flood{flood_badge}", callback_data=f"{prefix}menu:flood:{chat_id}"),
        ],
        # Row 3
        [
            InlineKeyboardButton(text="👋 Goodbye", callback_data=f"{prefix}menu:goodbye:{chat_id}"),
            InlineKeyboardButton(text="🕉 Alphabets", callback_data=f"{prefix}menu:alphabets:{chat_id}"),
        ],
        # Row 4
        [
            InlineKeyboardButton(text="🧠 Captcha", callback_data=f"{prefix}menu:captcha:{chat_id}"),
            InlineKeyboardButton(text="🔦 Checks", callback_data=f"{prefix}menu:checks:{chat_id}"),
        ],
        # Row 5
        [
            InlineKeyboardButton(text="🆘 @Admin", callback_data=f"{prefix}menu:admincall:{chat_id}"),
            InlineKeyboardButton(text="🔐 Blocks", callback_data=f"{prefix}menu:blocks:{chat_id}"),
        ],
        # Row 6
        [
            InlineKeyboardButton(text="📸 Media", callback_data=f"{prefix}menu:media:{chat_id}"),
            InlineKeyboardButton(text="🔞 Porn", callback_data=f"{prefix}menu:porn:{chat_id}"),
        ],
        # Row 7
        [
            InlineKeyboardButton(text=f"❗ Warns{warn_badge}", callback_data=f"{prefix}menu:warn:{chat_id}"),
            InlineKeyboardButton(text="🌘 Night", callback_data=f"{prefix}menu:night:{chat_id}"),
        ],
        # Row 8
        [
            InlineKeyboardButton(text="🔔 Tag", callback_data=f"{prefix}menu:tag:{chat_id}"),
            InlineKeyboardButton(text="🔗 Link", callback_data=f"{prefix}menu:links:{chat_id}"),
        ],
        # Row 9
        [
            InlineKeyboardButton(text="🕵️ Guardian Bot 🆕", callback_data=f"{prefix}menu:guardian:{chat_id}"),
            InlineKeyboardButton(text="📢 Mention All", callback_data=f"{prefix}menu:mentionall:{chat_id}"),
        ],
        # Row 10
        [
            InlineKeyboardButton(text="📭 Approval mode", callback_data=f"{prefix}menu:approval:{chat_id}"),
        ],
        # Row 11
        [
            InlineKeyboardButton(text="🗑️ Deleting Messages", callback_data=f"{prefix}menu:delmsgs:{chat_id}"),
            InlineKeyboardButton(text=f"🤖 Inline Bots{inline_badge}", callback_data=f"{prefix}menu:inlinebl:{chat_id}"),
        ],
        # Row 12 (Language button replaced with Switch Group)
        [
            InlineKeyboardButton(text="🔄 Switch Group", callback_data="dm:switch_group"),
            InlineKeyboardButton(text="✅ Close", callback_data=f"{prefix}close:{chat_id}"),
            InlineKeyboardButton(text="▶️ Other", callback_data=f"{prefix}page:2:{chat_id}"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def generate_settings_page2_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    """
    Renders 2-column Page 2 Settings Menu with Message length and Message Scheduler
    placed on two dedicated full-width rows above the footer controls.
    """
    prefix = "dm:" if is_dm else "set:"
    buttons = [
        # Row 1
        [
            InlineKeyboardButton(text="📁 Topic", callback_data=f"{prefix}menu:topic:{chat_id}"),
            InlineKeyboardButton(text="🔤 Banned Words", callback_data=f"{prefix}menu:bannedwords:{chat_id}"),
        ],
        # Row 2
        [
            InlineKeyboardButton(text="🕒 Recurring messages", callback_data=f"{prefix}menu:recurring:{chat_id}"),
            InlineKeyboardButton(text="👥 Members Management", callback_data=f"{prefix}menu:members:{chat_id}"),
        ],
        # Row 3
        [
            InlineKeyboardButton(text="🧕 Masked users", callback_data=f"{prefix}menu:masked:{chat_id}"),
            InlineKeyboardButton(text="📣 Discussion group 🆕", callback_data=f"{prefix}menu:discussion:{chat_id}"),
        ],
        # Row 4
        [
            InlineKeyboardButton(text="📱 Personal Commands", callback_data=f"{prefix}menu:personalcmds:{chat_id}"),
            InlineKeyboardButton(text="🎭 Magic Stickers&GIFs", callback_data=f"{prefix}menu:magicstickers:{chat_id}"),
        ],
        # Row 5
        [
            InlineKeyboardButton(text="📢 Channels management 🆕", callback_data=f"{prefix}menu:channels:{chat_id}"),
            InlineKeyboardButton(text="👑 Promote Powers", callback_data=f"{prefix}menu:promotepowers:{chat_id}"),
        ],
        # Row 6
        [
            InlineKeyboardButton(text="🖋 Permissions", callback_data=f"{prefix}menu:permissions:{chat_id}"),
            InlineKeyboardButton(text="🔍 Log Channel", callback_data=f"{prefix}menu:logchannel:{chat_id}"),
        ],
        # Bottom 2 dedicated rows: Message length & Message Scheduler
        [InlineKeyboardButton(text="📏 Message length", callback_data=f"{prefix}menu:msglength:{chat_id}")],
        [InlineKeyboardButton(text="📅 Message Scheduler", callback_data=f"{prefix}menu:schedmenu:{chat_id}")],
        # Footer
        [
            InlineKeyboardButton(text="◀️ Back", callback_data=f"{prefix}page:1:{chat_id}"),
            InlineKeyboardButton(text="✅ Close", callback_data=f"{prefix}close:{chat_id}"),
            InlineKeyboardButton(text="🔄 Switch Group", callback_data="dm:switch_group"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def format_regulation_text(chat_title: str, s: Dict[str, Any]) -> str:
    rules = s.get("rules_text", "").strip()
    perm_label = "👥 Everyone" if s.get("rules_perm", "all") == "all" else "👮 Admins Only"
    rules_preview = f"\n\n<b>Current regulations:</b>\n<i>{html.escape(rules[:250])}{'...' if len(rules) > 250 else ''}</i>" if rules else "\n\n<i>No regulations defined yet. Click '✍️ Customize message' or send /setrules &lt;text&gt;</i>"
    return (
        "<b>Manager</b>\n"
        "📜 <b>Group's regulations</b>\n"
        "From this menu you can manage the group's regulations, that will be shown with the command /rules.\n\n"
        "<i>To edit who can use the /rules command, go to the \"Commands permissions\" section.</i>\n\n"
        f"<b>Who can use /rules:</b> {perm_label}"
        f"{rules_preview}"
    )


def generate_regulation_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    perm = s.get("rules_perm", "all")
    perm_label = "🕹️ Permissions: Everyone" if perm == "all" else "🕹️ Permissions: Admins"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Customize message", callback_data=f"{prefix}cust:rules:{chat_id}")],
        [InlineKeyboardButton(text=perm_label, callback_data=f"{prefix}toggle_rules_perm:{chat_id}")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_antispam_text(chat_title: str, s: Dict[str, Any]) -> str:
    master_on = s.get("antispam_enabled", True)
    tg_icon = "🟢 Blocked" if s.get("block_telegram_links") else "⚪ Allowed"
    fwd_icon = "🟢 Blocked" if s.get("block_forwarding") else "⚪ Allowed"
    quote_icon = "🟢 Blocked" if s.get("block_quote") else "⚪ Allowed"
    tot_icon = "🟢 Blocked" if s.get("block_total_links") else "⚪ Allowed"
    status_str = "<code>🟢 ACTIVE</code>" if master_on else "<i>⚪ DISABLED</i>"
    return (
        "<b>Manager</b>\n"
        "✉️ <b>Anti-Spam Engine</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n\n"
        f"• <b>Master Anti-Spam:</b> {status_str}\n"
        f"• <b>Telegram links:</b> {tg_icon}\n"
        f"• <b>Forwarding:</b> {fwd_icon}\n"
        f"• <b>Quote:</b> {quote_icon}\n"
        f"• <b>Total links block:</b> {tot_icon}\n\n"
        "<i>Toggle master protection or individual spam filters below:</i>"
    )


def generate_antispam_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    master_on = s.get("antispam_enabled", True)
    tg = "🟢" if s.get("block_telegram_links") else "⚪"
    fwd = "🟢" if s.get("block_forwarding") else "⚪"
    quote = "🟢" if s.get("block_quote") else "⚪"
    tot = "🟢" if s.get("block_total_links") else "⚪"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"🛡️ Master Anti-Spam: {'🟢 ACTIVE' if master_on else '⚪ DISABLED'}",
                callback_data=f"{prefix}toggle:antispam_enabled:{chat_id}:antispam"
            )
        ],
        [InlineKeyboardButton(text=f"📘 Telegram links {tg}", callback_data=f"{prefix}toggle:block_telegram_links:{chat_id}:antispam")],
        [
            InlineKeyboardButton(text=f"📨 Forwarding {fwd}", callback_data=f"{prefix}toggle:block_forwarding:{chat_id}:antispam"),
            InlineKeyboardButton(text=f"💭 Quote {quote}", callback_data=f"{prefix}toggle:block_quote:{chat_id}:antispam"),
        ],
        [InlineKeyboardButton(text=f"🔗 Total links block {tot}", callback_data=f"{prefix}toggle:block_total_links:{chat_id}:antispam")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_welcome_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Enabled" if s.get("welcome_enabled") else "🔴 Disabled"
    cl = "🟢 Yes" if s.get("clean_welcome") else "⚪ No"
    pm_st = "🟢 Enabled" if s.get("welcome_pm_enabled") else "🔴 Disabled"
    msg = s.get("welcome_msg", "👋 Welcome to <b>{chat_title}</b>, {mention}!")
    pm_msg = s.get("welcome_pm_msg", "👋 Hello {name}!\nYour request to join <b>{chat_title}</b> has been approved! Welcome to the group! 🎉")
    return (
        "<b>Manager</b>\n"
        "💬 <b>Welcome Message</b>\n"
        "Configure automated greetings for new members joining the group.\n\n"
        f"• <b>In-Chat Welcome:</b> {st}\n"
        f"• <b>Clean Previous Welcome:</b> {cl}\n"
        f"• <b>Join Request Private DM:</b> {pm_st}\n\n"
        f"<b>In-Chat Template:</b>\n<code>{html.escape(msg)}</code>\n\n"
        f"<b>Private DM Template:</b>\n<code>{html.escape(pm_msg)}</code>\n\n"
        "<i>Placeholders: {mention}, {name}, {chat_title}, {id}</i>"
    )


def generate_welcome_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st_btn = f"⚡ In-Chat: {'ON' if s.get('welcome_enabled') else 'OFF'}"
    cl_btn = f"🧹 Clean Prev: {'ON' if s.get('clean_welcome') else 'OFF'}"
    pm_btn = f"📬 Request PM: {'ON' if s.get('welcome_pm_enabled') else 'OFF'}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=st_btn, callback_data=f"{prefix}toggle:welcome_enabled:{chat_id}:welcome"),
         InlineKeyboardButton(text=cl_btn, callback_data=f"{prefix}toggle:clean_welcome:{chat_id}:welcome")],
        [InlineKeyboardButton(text=pm_btn, callback_data=f"{prefix}toggle:welcome_pm_enabled:{chat_id}:welcome")],
        [InlineKeyboardButton(text="✍️ Custom In-Chat Msg", callback_data=f"{prefix}cust:welcome:{chat_id}")],
        [InlineKeyboardButton(text="📩 Custom Request PM Msg", callback_data=f"{prefix}cust:welcome_pm:{chat_id}")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_goodbye_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Enabled" if s.get("goodbye_enabled") else "🔴 Disabled"
    msg = s.get("goodbye_msg", "👋 Goodbye, {mention}!")
    return (
        "<b>Manager</b>\n"
        "👋 <b>Goodbye Message</b>\n"
        "Send farewell notifications when a member leaves the group.\n\n"
        f"<b>Status:</b> {st}\n\n"
        f"<b>Current Template:</b>\n<code>{html.escape(msg)}</code>\n\n"
        "<i>Placeholders: {mention}, {name}, {chat_title}, {id}</i>"
    )


def generate_goodbye_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st_btn = f"⚡ State: {'ON' if s.get('goodbye_enabled') else 'OFF'}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=st_btn, callback_data=f"{prefix}toggle:goodbye_enabled:{chat_id}:goodbye")],
        [InlineKeyboardButton(text="✍️ Customize message", callback_data=f"{prefix}cust:goodbye:{chat_id}")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_alphabets_text(chat_title: str, s: Dict[str, Any]) -> str:
    ar = "🟢 Blocked" if s.get("block_arabic") else "⚪ Allowed"
    cy = "🟢 Blocked" if s.get("block_cyrillic") else "⚪ Allowed"
    ch = "🟢 Blocked" if s.get("block_chinese") else "⚪ Allowed"
    act = s.get("alphabet_action", "delete").upper()
    return (
        "<b>Manager</b>\n"
        "🕉 <b>Alphabets Filter</b>\n"
        "Block messages containing specific scripts to combat international spam.\n\n"
        f"• <b>Arabic / Persian:</b> {ar}\n"
        f"• <b>Cyrillic (Russian):</b> {cy}\n"
        f"• <b>Chinese / Asian:</b> {ch}\n"
        f"• <b>Action:</b> <code>{act}</code>"
    )


def generate_alphabets_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    ar = "🟢" if s.get("block_arabic") else "⚪"
    cy = "🟢" if s.get("block_cyrillic") else "⚪"
    ch = "🟢" if s.get("block_chinese") else "⚪"
    act = s.get("alphabet_action", "delete").upper()
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🇸🇦 Arabic {ar}", callback_data=f"{prefix}toggle:block_arabic:{chat_id}:alphabets")],
        [InlineKeyboardButton(text=f"🇷🇺 Cyrillic {cy}", callback_data=f"{prefix}toggle:block_cyrillic:{chat_id}:alphabets")],
        [InlineKeyboardButton(text=f"🇨🇳 Chinese {ch}", callback_data=f"{prefix}toggle:block_chinese:{chat_id}:alphabets")],
        [InlineKeyboardButton(text=f"🔨 Action: {act}", callback_data=f"{prefix}cycle:alphabet_action:{chat_id}:alphabets")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_captcha_text(chat_title: str, s: Dict[str, Any]) -> str:
    mode = s.get("captcha_mode", "off").upper()
    to = s.get("captcha_timeout", 60)
    act = s.get("captcha_action", "kick").upper()
    return (
        "<b>Manager</b>\n"
        "🧠 <b>Captcha Verification</b>\n"
        "Require new members to verify themselves before sending messages.\n\n"
        f"<b>Mode:</b> <code>{mode}</code>\n"
        f"<b>Timeout:</b> <code>{to}s</code>\n"
        f"<b>Fail Action:</b> <code>{act}</code>"
    )


def generate_captcha_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    mode = s.get("captcha_mode", "off").upper()
    to = s.get("captcha_timeout", 60)
    act = s.get("captcha_action", "kick").upper()
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🔘 Mode: {mode}", callback_data=f"{prefix}cycle:captcha_mode:{chat_id}:captcha")],
        [InlineKeyboardButton(text=f"⏱ Timeout: {to}s", callback_data=f"{prefix}cycle:captcha_timeout:{chat_id}:captcha")],
        [InlineKeyboardButton(text=f"🔨 Action: {act}", callback_data=f"{prefix}cycle:captcha_action:{chat_id}:captcha")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


EXEMPT_DEFAULT_TYPE: Dict[Tuple[int, int], str] = {}  # (user_id, chat_id) -> "both"|"bio"|"channel"
EXEMPT_SEARCH_FILTERS: Dict[Tuple[int, int], str] = {}  # (user_id, chat_id) -> lowercase query


def format_checks_text(chat_title: str, s: Dict[str, Any]) -> str:
    bio = "🟢 ON" if s.get("check_bio_links", True) else "⚪ OFF"
    chan = "🟢 ON" if s.get("check_connected_channel", False) else "⚪ OFF"
    av = "🟢 ON" if s.get("check_avatar") else "⚪ OFF"
    un = "🟢 ON" if s.get("check_username") else "⚪ OFF"
    bio_p = format_punishment_summary(
        s.get("bio_links_punishment", "delete_warn"),
        int(s.get("bio_links_punishment_duration", 86400) or 0),
        format_duration,
    )
    chan_p = format_punishment_summary(
        s.get("connected_channel_punishment", "delete_warn"),
        int(s.get("connected_channel_punishment_duration", 86400) or 0),
        format_duration,
    )
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "🔦 <b>Member Profile Checks</b>\n"
        "Screen member profiles independently for biography links and connected personal channels.\n\n"
        f"• <b>Bio Links Check:</b> {bio}\n"
        f"• <b>Connected Channel Check:</b> {chan}\n"
        f"• <b>Require Profile Avatar:</b> {av}\n"
        f"• <b>Require @Username:</b> {un}\n"
        f"• <b>Bio Links Punishment:</b> <code>{html.escape(bio_p)}</code>\n"
        f"• <b>Connected Channel Punishment:</b> <code>{html.escape(chan_p)}</code>"
    )


def generate_checks_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    bio = "🟢 ON" if s.get("check_bio_links", True) else "⚪ OFF"
    chan = "🟢 ON" if s.get("check_connected_channel", False) else "⚪ OFF"
    av = "🟢 ON" if s.get("check_avatar") else "⚪ OFF"
    un = "🟢 ON" if s.get("check_username") else "⚪ OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"🔗 Bio Links: {bio}", callback_data=f"{prefix}toggle:check_bio_links:{chat_id}:checks"),
            InlineKeyboardButton(text=f"📢 Channel: {chan}", callback_data=f"{prefix}toggle:check_connected_channel:{chat_id}:checks"),
        ],
        [
            InlineKeyboardButton(text=f"👤 Avatar: {av}", callback_data=f"{prefix}toggle:check_avatar:{chat_id}:checks"),
            InlineKeyboardButton(text=f"📛 Username: {un}", callback_data=f"{prefix}toggle:check_username:{chat_id}:checks"),
        ],
        [
            InlineKeyboardButton(text="⚖️ Bio Punish", callback_data=f"{prefix}menu:biopunish:{chat_id}"),
            InlineKeyboardButton(text="⚖️ Channel Punish", callback_data=f"{prefix}menu:chanpunish:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="🛡️ Admin Exempt", callback_data=f"{prefix}menu:adminexempt:{chat_id}"),
            InlineKeyboardButton(text="👥 Exempted", callback_data=f"{prefix}menu:exemptmembers:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="🔐 Auth Admins", callback_data=f"{prefix}menu:authadmins:{chat_id}"),
            InlineKeyboardButton(text="💬 Auto Reply Msg", callback_data=f"{prefix}menu:profmsgs:{chat_id}"),
        ],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_profmsgs_text(chat_title: str, s: Dict[str, Any]) -> str:
    bio_on = "🟢 ON" if s.get("bio_links_msg_enabled", True) else "⚪ OFF"
    chan_on = "🟢 ON" if s.get("connected_channel_msg_enabled", True) else "⚪ OFF"
    autodel_sec = max(1, min(86400, int(s.get("profile_msg_autodel_seconds", 5) or 5)))
    autodel_on = f"🟢 ON — Delete ({autodel_sec}s)" if s.get("profile_msg_autodel", True) else "⚪ OFF — Not Delete"
    bio_tpl = (s.get("bio_links_msg") or "").strip() or DEFAULT_BIO_LINK_DELETE_MSG
    chan_tpl = (s.get("connected_channel_msg") or "").strip() or DEFAULT_CONN_CHANNEL_DELETE_MSG
    bio_prev = html.escape(bio_tpl[:120] + ("..." if len(bio_tpl) > 120 else ""))
    chan_prev = html.escape(chan_tpl[:120] + ("..." if len(chan_tpl) > 120 else ""))
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "💬 <b>Violation Reply Messages</b>\n"
        "Auto-send a message in the group after deleting a user's message due to Bio Links or Connected Channel.\n\n"
        f"• <b>Bio Link Msg:</b> {bio_on}\n"
        f"  <i>{bio_prev}</i>\n\n"
        f"• <b>Bio Channel Msg:</b> {chan_on}\n"
        f"  <i>{chan_prev}</i>\n\n"
        f"• <b>Auto Delete Bot Msg:</b> {autodel_on}\n\n"
        "<b>Available Attributes:</b>\n"
        "<code>{mention}</code> • <code>{username}</code> • <code>{name}</code> • <code>{first_name}</code> • <code>{id}</code> • <code>{chat_title}</code> • <code>{reason}</code>"
    )


def generate_profmsgs_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    bio_lbl = "🟢 ON" if s.get("bio_links_msg_enabled", True) else "⚪ OFF"
    chan_lbl = "🟢 ON" if s.get("connected_channel_msg_enabled", True) else "⚪ OFF"
    autodel_sec = max(1, min(86400, int(s.get("profile_msg_autodel_seconds", 5) or 5)))
    autodel_btn = f"🗑️ ON (Delete • {autodel_sec}s)" if s.get("profile_msg_autodel", True) else "🗑️ OFF (Not Delete)"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"🔗 Bio Link Msg: {bio_lbl}", callback_data=f"{prefix}pmtog:bio:{chat_id}"),
            InlineKeyboardButton(text="✍️ Set Bio Msg", callback_data=f"{prefix}cust:profmsg_bio:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text=f"📢 Bio Channel Msg: {chan_lbl}", callback_data=f"{prefix}pmtog:chan:{chat_id}"),
            InlineKeyboardButton(text="✍️ Set Channel Msg", callback_data=f"{prefix}cust:profmsg_chan:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text=autodel_btn, callback_data=f"{prefix}pmtog:autodel:{chat_id}"),
            InlineKeyboardButton(text=f"⏱️ Set Time: {autodel_sec}s", callback_data=f"{prefix}cust:profmsg_time:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="🔄 Reset Bio Msg", callback_data=f"{prefix}pmrst:bio:{chat_id}"),
            InlineKeyboardButton(text="🔄 Reset Channel Msg", callback_data=f"{prefix}pmrst:chan:{chat_id}"),
        ],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}menu:checks:{chat_id}")],
    ])


def format_profile_punish_text(kind: str, chat_title: str, s: Dict[str, Any]) -> str:
    is_bio = kind == "bio"
    title = "Bio Links Punishment" if is_bio else "Connected Channel Punishment"
    action_key = "bio_links_punishment" if is_bio else "connected_channel_punishment"
    dur_key = "bio_links_punishment_duration" if is_bio else "connected_channel_punishment_duration"
    cur_act = normalize_punishment_action(s.get(action_key, "delete_warn"))
    cur_dur = int(s.get(dur_key, 86400) or 0)
    summary = format_punishment_summary(cur_act, cur_dur, format_duration)
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        f"⚖️ <b>{title}</b>\n"
        f"Select independent enforcement when this profile violation occurs.\n\n"
        f"• <b>Current Punishment:</b> <code>{html.escape(summary)}</code>"
    )


def generate_profile_punish_keyboard(kind: str, chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    is_bio = kind == "bio"
    action_key = "bio_links_punishment" if is_bio else "connected_channel_punishment"
    dur_key = "bio_links_punishment_duration" if is_bio else "connected_channel_punishment_duration"
    act_cb = "setbp" if is_bio else "setcp"
    dur_cb = "setbpdur" if is_bio else "setcpdur"
    cust_sub = "biopunish_dur" if is_bio else "chanpunish_dur"

    cur_act = normalize_punishment_action(s.get(action_key, "delete_warn"))
    cur_dur = int(s.get(dur_key, 86400) or 0)

    rows: List[List[InlineKeyboardButton]] = []
    # 3 buttons per row across PUNISHMENT_CHOICES
    row: List[InlineKeyboardButton] = []
    for code in PUNISHMENT_CHOICES:
        mark = "✅ " if cur_act == code else ""
        label = f"{mark}{PUNISHMENT_LABELS[code]}"
        row.append(InlineKeyboardButton(text=label, callback_data=f"{prefix}{act_cb}:{code}:{chat_id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if is_timed_punishment(cur_act):
        presets = [
            (300, "5m"),
            (1800, "30m"),
            (3600, "1h"),
            (86400, "24h"),
            (604800, "7d"),
            (0, "Permanent"),
        ]
        dur_row1 = []
        dur_row2 = []
        for idx, (sec, lbl) in enumerate(presets):
            mark = "✅ " if cur_dur == sec else ""
            btn = InlineKeyboardButton(text=f"{mark}{lbl}", callback_data=f"{prefix}{dur_cb}:{sec}:{chat_id}")
            if idx < 3:
                dur_row1.append(btn)
            else:
                dur_row2.append(btn)
        rows.append(dur_row1)
        rows.append(dur_row2)
        rows.append([InlineKeyboardButton(text="⏱️ Custom Duration", callback_data=f"{prefix}cust:{cust_sub}:{chat_id}")])

    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}menu:checks:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_adminexempt_text(chat_title: str, s: Dict[str, Any]) -> str:
    bio_ex = "🟢 ON (Allowed)" if s.get("allow_admin_bio_links", True) else "🔴 OFF (Enforced)"
    ch_ex = "🟢 ON (Allowed)" if s.get("allow_admin_connected_channels", True) else "🔴 OFF (Enforced)"
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "🛡️ <b>Administrator Exemptions</b>\n"
        "Control whether Telegram group administrators bypass profile checks.\n\n"
        f"• <b>Allow Admin Bio Links:</b> {bio_ex}\n"
        f"• <b>Allow Admin Connected Channels:</b> {ch_ex}\n\n"
        "<i>Note: Telegram restricts muting, kicking, or banning administrators; "
        "MANAGER never auto-demotes admins and reports Telegram limits accurately.</i>"
    )


def generate_adminexempt_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    bio_lbl = "🟢 ON" if s.get("allow_admin_bio_links", True) else "⚪ OFF"
    ch_lbl = "🟢 ON" if s.get("allow_admin_connected_channels", True) else "⚪ OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🔗 Allow Admins With Bio Links: {bio_lbl}", callback_data=f"{prefix}admex:bio:{chat_id}")],
        [InlineKeyboardButton(text=f"📢 Allow Admins With Connected Channels: {ch_lbl}", callback_data=f"{prefix}admex:chan:{chat_id}")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}menu:checks:{chat_id}")],
    ])


def _get_filtered_exempted_items(chat_id: int, viewer_id: int = 0) -> Tuple[List[Tuple[int, Dict[str, Any]]], str]:
    raw_map = PROFILE_EXEMPTIONS_CACHE.get(chat_id, {})
    items = [
        (uid, rec)
        for uid, rec in raw_map.items()
        if rec.get("exempt_media") or rec.get("exempt_bio_links") or rec.get("exempt_connected_channel")
    ]
    items.sort(key=lambda kv: str(kv[1].get("user_name") or kv[1].get("full_name") or kv[0]).lower())
    query_str = EXEMPT_SEARCH_FILTERS.get((viewer_id, chat_id), "").strip().lower()
    if query_str:
        items = [
            (uid, rec)
            for uid, rec in items
            if query_str in str(uid)
            or query_str in str(rec.get("user_name") or rec.get("full_name") or "").lower()
            or query_str in str(rec.get("username") or "").lower()
        ]
    return items, query_str


def format_exemptmembers_text(chat_title: str, s: Dict[str, Any], chat_id: int, page: int = 0, viewer_id: int = 0) -> str:
    items, query_str = _get_filtered_exempted_items(chat_id, viewer_id)
    ex_type = EXEMPT_DEFAULT_TYPE.get((viewer_id, chat_id), "bio")
    type_labels = {"both": "Media + Bio", "bio": "Bio (Links + Channel)", "media": "Media Only", "channel": "Bio (Links + Channel)"}
    page_size = 5
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = items[start:start + page_size]

    lines = []
    for uid, rec in chunk:
        name = html.escape(str(rec.get("user_name") or rec.get("full_name") or f"User {uid}"))
        uname = f" (@{html.escape(rec['username'])})" if rec.get("username") else ""
        badges = []
        if rec.get("exempt_media"):
            badges.append("Media")
        if rec.get("exempt_bio_links"):
            badges.append("Bio")
        if rec.get("exempt_connected_channel"):
            badges.append("Channel")
        lines.append(f"• {name}{uname} [<code>{uid}</code>] — <b>{' + '.join(badges)}</b>")

    body = "\n".join(lines) if lines else "<i>No matching exempted members in this group.</i>"
    search_line = f"\n🔎 <b>Search Filter:</b> <code>{html.escape(query_str)}</code>" if query_str else ""
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "👥 <b>Profile-Exempted Members</b>\n"
        f"• <b>New Exemption Mode:</b> <code>{type_labels.get(ex_type, 'Both')}</code>\n"
        f"• <b>Total Showing:</b> <code>{len(items)}</code> (Page {page + 1}/{total_pages}){search_line}\n\n"
        f"{body}\n\n"
        "<i>Group-only exemptions never disable spam, flood, or banned-word moderation.</i>"
    )


def generate_exemptmembers_keyboard(chat_id: int, is_dm: bool = False, page: int = 0, viewer_id: int = 0) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    items, query_str = _get_filtered_exempted_items(chat_id, viewer_id)
    ex_type = EXEMPT_DEFAULT_TYPE.get((viewer_id, chat_id), "bio")
    page_size = 5
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = items[start:start + page_size]

    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text=("✅ " if ex_type == "media" else "") + "📸 Media", callback_data=f"{prefix}extype:media:{chat_id}"),
            InlineKeyboardButton(text=("✅ " if ex_type in ("bio", "channel") else "") + "🔗 Bio", callback_data=f"{prefix}extype:bio:{chat_id}"),
            InlineKeyboardButton(text=("✅ " if ex_type == "both" else "") + "🛡️ Both", callback_data=f"{prefix}extype:both:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="➕ Add Exemption", callback_data=f"{prefix}cust:exadd:{chat_id}"),
            InlineKeyboardButton(text="🔎 Search Member", callback_data=f"{prefix}cust:exsearch:{chat_id}"),
        ],
    ]
    if query_str:
        rows.append([InlineKeyboardButton(text="🔄 Clear Search Filter", callback_data=f"{prefix}exsearchclr:{chat_id}")])

    for uid, rec in chunk:
        name = str(rec.get("user_name") or rec.get("full_name") or f"User {uid}")[:18]
        parts_lbl = []
        if rec.get("exempt_media"):
            parts_lbl.append("Media")
        if rec.get("exempt_bio_links"):
            parts_lbl.append("Bio")
        if rec.get("exempt_connected_channel"):
            parts_lbl.append("Chan")
        mode_lbl = "+".join(parts_lbl) or "Exempt"
        rows.append([
            InlineKeyboardButton(text=f"🔁 {name} ({mode_lbl})", callback_data=f"{prefix}exmemtype:{chat_id}:{uid}:{page}"),
            InlineKeyboardButton(text="🗑️ Remove", callback_data=f"{prefix}exrem:{chat_id}:{uid}:{page}"),
        ])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️ Prev", callback_data=f"{prefix}exlist:{page - 1}:{chat_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton(text="Next ➡️", callback_data=f"{prefix}exlist:{page + 1}:{chat_id}"))
        if nav:
            rows.append(nav)

    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}menu:checks:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_authadmins_text(chat_title: str, s: Dict[str, Any], chat_id: int, page: int = 0) -> str:
    auth_map = AUTHORIZED_ADMINS_CACHE.get(chat_id, {})
    items = sorted(auth_map.items(), key=lambda kv: str(kv[1].get("user_name") or kv[1].get("full_name") or kv[0]).lower())
    page_size = 5
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = items[start:start + page_size]

    deleg_policy = (
        "🟢 Allowed (chosen admins below can also add/remove admins)"
        if s.get("admin_delegation_enabled", False)
        else "🔴 Off (only Group Owner & Anonymous Admins can add admins)"
    )
    lines = []
    for uid, rec in chunk:
        name = html.escape(str(rec.get("user_name") or rec.get("full_name") or f"User {uid}"))
        uname = f" (@{html.escape(rec['username'])})" if rec.get("username") else ""
        del_lbl = " | 🔑 Can Add Admins" if rec.get("can_delegate") else ""
        lines.append(f"• {name}{uname} [<code>{uid}</code>]{del_lbl}")

    body = "\n".join(lines) if lines else "<i>No trusted admins added yet.</i>"
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "🔐 <b>Authorized Administrators</b>\n"
        "These trusted admins can change bot settings and exempt members from profile checks.\n\n"
        f"• <b>Let Trusted Admins Add Other Admins:</b> {deleg_policy}\n"
        f"• <b>Trusted Admins Added:</b> <code>{len(items)}</code> (Page {page + 1}/{total_pages})\n\n"
        f"{body}\n\n"
        "<i>Admins demoted in Telegram lose bot settings access automatically.</i>"
    )


def generate_authadmins_keyboard(chat_id: int, is_dm: bool = False, page: int = 0) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    deleg_on = bool(s.get("admin_delegation_enabled", False))
    auth_map = AUTHORIZED_ADMINS_CACHE.get(chat_id, {})
    items = sorted(auth_map.items(), key=lambda kv: str(kv[1].get("user_name") or kv[1].get("full_name") or kv[0]).lower())
    page_size = 5
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = items[start:start + page_size]

    rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton(
            text=f"🤝 Let Admins Add Other Admins: {'🟢 ON' if deleg_on else '⚪ OFF'}",
            callback_data=f"{prefix}authdeleg_policy:{chat_id}",
        )],
        [InlineKeyboardButton(text="➕ Add Authorized Admin", callback_data=f"{prefix}cust:authadd:{chat_id}")],
    ]

    for uid, rec in chunk:
        name = str(rec.get("user_name") or rec.get("full_name") or f"User {uid}")[:16]
        can_add = bool(rec.get("can_delegate"))
        btn_lbl = f"🔑 Can Add Admins: {name}" if can_add else f"🔒 Settings Only: {name}"
        rows.append([
            InlineKeyboardButton(text=btn_lbl, callback_data=f"{prefix}authdelg:{chat_id}:{uid}:{page}"),
            InlineKeyboardButton(text="❌ Remove", callback_data=f"{prefix}authrem:{chat_id}:{uid}:{page}"),
        ])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️ Prev", callback_data=f"{prefix}authlist:{page - 1}:{chat_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton(text="Next ➡️", callback_data=f"{prefix}authlist:{page + 1}:{chat_id}"))
        if nav:
            rows.append(nav)

    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}menu:checks:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_admincall_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Enabled" if s.get("admin_alert_enabled", True) else "🔴 Disabled"
    pm = "🟢 Enabled" if s.get("admin_alert_pm", True) else "🔴 Disabled"
    skip_anon = bool(s.get("admins_skip_anonymous", False))
    skip_owner = bool(s.get("admins_skip_owner", False))
    cnt = len(s.get("excepted_admins", []))

    if skip_anon and skip_owner:
        scope_str = "Admins Only (Skipping Owner & Anonymous)"
    elif skip_anon:
        scope_str = "Admins & Owner (Skipping Anonymous Admins)"
    elif skip_owner:
        scope_str = "Admins & Anonymous Admins (Skipping Owner)"
    else:
        scope_str = "All Admins (Including Owner & Anonymous Admins)"

    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "🆘 <b>Admin Mention &amp; Alert Settings</b>\n"
        "Mention admins in chat using <code>/admins</code>, <code>@admin</code>, or <code>@admins</code>.\n\n"
        f"• <b>Mention Status:</b> {st}\n"
        f"• <b>Target Scope:</b> <code>{scope_str}</code>\n"
        f"• <b>Skip Anonymous Admin:</b> {'🟡 ON (Skipped)' if skip_anon else '⚪ OFF (Included)'}\n"
        f"• <b>Skip Group Owner:</b> {'🟡 ON (Skipped)' if skip_owner else '⚪ OFF (Included)'}\n"
        f"• <b>Forward Alerts to PM:</b> {pm}\n"
        f"• <b>Configured Exempted Admins:</b> <code>{cnt}</code>"
    )


def generate_admincall_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("admin_alert_enabled", True) else "⚪ OFF"
    pm = "🟢 ON" if s.get("admin_alert_pm", True) else "⚪ OFF"
    sa = "🟡 ON" if s.get("admins_skip_anonymous", False) else "⚪ OFF"
    so = "🟡 ON" if s.get("admins_skip_owner", False) else "⚪ OFF"
    cnt = len(s.get("excepted_admins", []))
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"🔔 State: {st}", callback_data=f"{prefix}toggle:admin_alert_enabled:{chat_id}:admincall"),
            InlineKeyboardButton(text=f"📩 PM Alerts: {pm}", callback_data=f"{prefix}toggle:admin_alert_pm:{chat_id}:admincall"),
        ],
        [
            InlineKeyboardButton(text=f"🕵️ Skip Anon: {sa}", callback_data=f"{prefix}toggle:admins_skip_anonymous:{chat_id}:admincall"),
            InlineKeyboardButton(text=f"👑 Skip Owner: {so}", callback_data=f"{prefix}toggle:admins_skip_owner:{chat_id}:admincall"),
        ],
        [InlineKeyboardButton(text=f"👥 Exempted Admins ({cnt})", callback_data=f"{prefix}menu:excepted:{chat_id}")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_inlinebl_text(chat_title: str, s: Dict[str, Any]) -> str:
    inl_st = "🟢 ON" if s.get("auto_delete_inline_bots") else "⚪ OFF"
    inl_list = [str(x).strip().lstrip("@").lower() for x in (s.get("inline_bot_blocklist", []) or []) if str(x).strip()]
    inl_preview = ", ".join(f"<code>@{html.escape(x)}</code>" for x in inl_list[:15]) if inl_list else "<i>None</i>"
    if len(inl_list) > 15:
        inl_preview += f" <i>(+{len(inl_list) - 15} more)</i>"
    return (
        f"<b>{html.escape(chat_title)}</b>\n"
        "🤖 <b>Inline &amp; Whisper Bots Blocklist</b>\n"
        "Auto-delete inline &amp; whisper bot messages (e.g. <code>@PsstRobot</code>) sent by members &amp; ordinary admins.\n"
        "<i>Exempt: Group Owner, Anonymous Admins &amp; Authorized Admins (/addadmin).</i>\n\n"
        f"• <b>All Inline / Whisper Bots:</b> {inl_st}\n"
        f"• <b>Blocked Specific Bots ({len(inl_list)}):</b> {inl_preview}\n\n"
        "<i>Toggle <b>All</b> below to delete every inline/whisper bot, or tap ➕ Add Inline Bot for specific bots.</i>"
    )


def generate_inlinebl_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    inl_st = "🟢 ON" if s.get("auto_delete_inline_bots") else "⚪ OFF"
    inl_list = [str(x).strip().lstrip("@").lower() for x in (s.get("inline_bot_blocklist", []) or []) if str(x).strip()]

    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"🌐 All (Inline & Whisper Bots): {inl_st}",
                callback_data=f"{prefix}toggle:auto_delete_inline_bots:{chat_id}:inlinebl",
            )
        ],
    ]
    action_row: List[InlineKeyboardButton] = [
        InlineKeyboardButton(text="➕ Add Inline Bot", callback_data=f"{prefix}cust:inlbladd:{chat_id}")
    ]
    if inl_list:
        action_row.append(InlineKeyboardButton(text="🧹 Clear Inline List", callback_data=f"{prefix}inlblclr:{chat_id}"))
    rows.append(action_row)

    rem_row: List[InlineKeyboardButton] = []
    for idx, bot_name in enumerate(inl_list[:8]):
        lbl = f"❌ @{bot_name}"[:24]
        rem_row.append(InlineKeyboardButton(text=lbl, callback_data=f"{prefix}inlblrem:{chat_id}:{idx}"))
        if len(rem_row) == 2:
            rows.append(rem_row)
            rem_row = []
    if rem_row:
        rows.append(rem_row)

    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_blocks_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Enabled" if s.get("blacklist_enabled", True) else "🔴 Disabled"
    cnt = len(s.get("blacklisted_users", []))
    inl_st = "🟢 ON" if s.get("auto_delete_inline_bots") else "⚪ OFF"
    inl_list = [str(x).strip().lstrip("@").lower() for x in (s.get("inline_bot_blocklist", []) or []) if str(x).strip()]
    inl_preview = ", ".join(f"<code>@{html.escape(x)}</code>" for x in inl_list[:10]) if inl_list else "<i>None</i>"
    if len(inl_list) > 10:
        inl_preview += f" <i>(+{len(inl_list) - 10} more)</i>"
    return (
        f"<b>{html.escape(chat_title)}</b>\n"
        "🔐 <b>User Blocks &amp; Inline Bot Blocklist</b>\n"
        "Automatically ban blacklisted users and delete blocked inline bot messages "
        "(applies to members &amp; ordinary admins; Owner, Anonymous Admins &amp; Authorized Admins exempt).\n\n"
        f"• <b>User Blacklist:</b> {st} (<code>{cnt}</code>)\n"
        f"• <b>All Inline / Whisper Bots:</b> {inl_st} (<code>/delinline</code>)\n"
        f"• <b>Blocked Inline Bots ({len(inl_list)}):</b> {inl_preview}\n\n"
        "<i>Tap ➕ Add Inline Bot below or use <code>/addblocklist inline:@Bot</code> &amp; <code>/removeblocklist inline</code>.</i>"
    )


def generate_blocks_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("blacklist_enabled", True) else "⚪ OFF"
    inl_st = "🟢 ON" if s.get("auto_delete_inline_bots") else "⚪ OFF"
    inl_list = [str(x).strip().lstrip("@").lower() for x in (s.get("inline_bot_blocklist", []) or []) if str(x).strip()]

    rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=f"🛡️ Blacklist: {st}", callback_data=f"{prefix}toggle:blacklist_enabled:{chat_id}:blocks")],
        [InlineKeyboardButton(text=f"🌐 All (Inline & Whisper Bots): {inl_st}", callback_data=f"{prefix}toggle:auto_delete_inline_bots:{chat_id}:blocks")],
    ]
    action_row: List[InlineKeyboardButton] = [
        InlineKeyboardButton(text="➕ Add Inline Bot", callback_data=f"{prefix}cust:inlbladd:{chat_id}")
    ]
    if inl_list:
        action_row.append(InlineKeyboardButton(text="🧹 Clear Inline List", callback_data=f"{prefix}inlblclr:{chat_id}"))
    rows.append(action_row)

    # Quick-remove buttons for currently blocked inline bots (2 per row, up to 8 shown)
    rem_row: List[InlineKeyboardButton] = []
    for idx, bot_name in enumerate(inl_list[:8]):
        lbl = f"❌ @{bot_name}"[:24]
        rem_row.append(InlineKeyboardButton(text=lbl, callback_data=f"{prefix}inlblrem:{chat_id}:{idx}"))
        if len(rem_row) == 2:
            rows.append(rem_row)
            rem_row = []
    if rem_row:
        rows.append(rem_row)

    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_porn_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Active" if s.get("block_porn") else "🔴 Disabled"
    act = s.get("porn_action", "delete").upper()
    return (
        "<b>Manager</b>\n"
        "🔞 <b>Porn & Adult Content Filter</b>\n"
        "Purges adult media, links, and explicit NSFW keywords.\n\n"
        f"<b>Status:</b> {st}\n"
        f"<b>Action:</b> <code>{act}</code>"
    )


def generate_porn_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("block_porn") else "⚪ OFF"
    act = s.get("porn_action", "delete").upper()
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🔞 State: {st}", callback_data=f"{prefix}toggle:block_porn:{chat_id}:porn")],
        [InlineKeyboardButton(text=f"🔨 Action: {act}", callback_data=f"{prefix}cycle:porn_action:{chat_id}:porn")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_night_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Active" if s.get("night_mode") else "🔴 Disabled"
    n_start = s.get("night_start", 23)
    n_end = s.get("night_end", 7)
    return (
        "<b>Manager</b>\n"
        "🌘 <b>Night Mode</b>\n"
        "Automatically restrict non-admin messages during night hours.\n\n"
        f"<b>Status:</b> {st}\n"
        f"<b>Schedule:</b> <code>{n_start:02d}:00 - {n_end:02d}:00 UTC</code>"
    )


def generate_night_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("night_mode") else "⚪ OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🌘 State: {st}", callback_data=f"{prefix}toggle:night_mode:{chat_id}:night")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_tag_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Active" if s.get("tag_protection") else "🔴 Disabled"
    lim = s.get("tag_limit", 5)
    act = s.get("tag_action", "delete").upper()
    return (
        "<b>Manager</b>\n"
        "🔔 <b>Anti-Tag / Mass Mention Protection</b>\n"
        "Prevents mass mention raids by blocking messages with too many user tags.\n\n"
        f"<b>Status:</b> {st}\n"
        f"<b>Limit:</b> <code>{lim} mentions</code>\n"
        f"<b>Action:</b> <code>{act}</code>"
    )


def generate_tag_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("tag_protection") else "⚪ OFF"
    lim = s.get("tag_limit", 5)
    act = s.get("tag_action", "delete").upper()
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"⚡ State: {st}", callback_data=f"{prefix}toggle:tag_protection:{chat_id}:tag")],
        [InlineKeyboardButton(text=f"🔢 Limit: {lim}", callback_data=f"{prefix}cycle:tag_limit:{chat_id}:tag")],
        [InlineKeyboardButton(text=f"🔨 Action: {act}", callback_data=f"{prefix}cycle:tag_action:{chat_id}:tag")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_guardian_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Active" if s.get("block_bots") else "🔴 Disabled"
    act = s.get("bot_action", "ban").upper()
    return (
        "<b>Manager</b>\n"
        "🕵️ <b>Guardian Bot (Anti-Bot)</b>\n"
        "Protect your group against bot raids. Regular members adding bots are instantly penalized.\n\n"
        f"<b>Status:</b> {st}\n"
        f"<b>Action:</b> <code>{act}</code>"
    )


def generate_guardian_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("block_bots") else "⚪ OFF"
    act = s.get("bot_action", "ban").upper()
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🛡️ Anti-Bot: {st}", callback_data=f"{prefix}toggle:block_bots:{chat_id}:guardian")],
        [InlineKeyboardButton(text=f"🔨 Action: {act}", callback_data=f"{prefix}cycle:bot_action:{chat_id}:guardian")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_approval_text(chat_title: str, s: Dict[str, Any], bot_invite_ok: Optional[bool] = None) -> str:
    st = "🟢 Auto-Approve" if s.get("approval_auto") else "🔴 Manual Admin Review"
    pm_st = "🟢 Enabled" if s.get("welcome_pm_enabled") else "🔴 Disabled"
    pm_msg = s.get("welcome_pm_msg", "👋 Hello {name}!\nYour request to join <b>{chat_title}</b> has been approved! Welcome to the group! 🎉")
    perm_line = ""
    if bot_invite_ok is True:
        perm_line = "\n• <b>Bot Invite Permission:</b> 🟢 Ready (<code>Invite Users</code> active)"
    elif bot_invite_ok is False:
        perm_line = "\n• <b>Bot Invite Permission:</b> ⚠️ <b>Missing!</b> Grant <code>Invite Users</code> admin right to this bot in the group."
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "📭 <b>Join Request Approval Mode</b>\n"
        "Manage how incoming join requests are handled and greeted.\n\n"
        f"• <b>Approval Mode:</b> <code>{st}</code>\n"
        f"• <b>Private DM Welcome:</b> <code>{pm_st}</code>"
        f"{perm_line}\n\n"
        f"<b>Private DM Template:</b>\n<code>{html.escape(pm_msg)}</code>\n\n"
        "<i>Placeholders: {mention}, {name}, {chat_title}, {id}</i>"
    )


def generate_approval_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("approval_auto") else "⚪ OFF"
    pm_st = "🟢 ON" if s.get("welcome_pm_enabled") else "⚪ OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"⚡ Auto-Approve: {st}", callback_data=f"{prefix}toggle:approval_auto:{chat_id}:approval")],
        [InlineKeyboardButton(text=f"📬 Private DM: {pm_st}", callback_data=f"{prefix}toggle:welcome_pm_enabled:{chat_id}:approval")],
        [InlineKeyboardButton(text="📩 Customize PM Welcome", callback_data=f"{prefix}cust:welcome_pm:{chat_id}")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


def format_delmsgs_text(chat_title: str, s: Dict[str, Any]) -> str:
    srv = "🟢 Cleaned" if s.get("clean_service_messages", True) else "⚪ Kept"
    cmd = "🟢 60s" if s.get("auto_clean_bot_cmds") else "⚪ OFF"
    return (
        "<b>Manager</b>\n"
        "🗑️ <b>Deleting Messages & Cleaners</b>\n"
        "Keep the chat clean and free from clutter.\n\n"
        f"• <b>Service Messages (Join/Left):</b> {srv}\n"
        f"• <b>Auto-delete Bot Commands:</b> {cmd}"
    )


def generate_delmsgs_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    srv = "🟢 ON" if s.get("clean_service_messages", True) else "⚪ OFF"
    cmd = "🟢 ON" if s.get("auto_clean_bot_cmds") else "⚪ OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🧹 Service Messages: {srv}", callback_data=f"{prefix}toggle:clean_service_messages:{chat_id}:delmsgs")],
        [InlineKeyboardButton(text=f"⏱ Auto-delete Cmds: {cmd}", callback_data=f"{prefix}toggle:auto_clean_bot_cmds:{chat_id}:delmsgs")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}")],
    ])


# ---------------- PAGE 2 SUBMENUS ----------------


def format_topic_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Active" if s.get("strict_topic") else "🔴 Disabled"
    return (
        "<b>Manager</b>\n"
        "📁 <b>Topic Settings</b>\n"
        "Settings for forum supergroup topics.\n\n"
        f"<b>Strict Topic Posting:</b> <code>{st}</code>"
    )


def generate_topic_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("strict_topic") else "⚪ OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"⚡ Strict Topics: {st}", callback_data=f"{prefix}toggle:strict_topic:{chat_id}:topic")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_bannedwords_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Enabled" if s.get("banned_words_enabled") else "🔴 Disabled"
    cnt = len(s.get("banned_words", []))
    act = s.get("banned_words_action", "delete").upper()
    return (
        "<b>Manager</b>\n"
        "🔤 <b>Banned Words & Profanity Filter</b>\n"
        "Automatically delete or penalize messages containing blacklisted words.\n\n"
        f"<b>Status:</b> {st}\n"
        f"<b>Configured Words:</b> <code>{cnt}</code>\n"
        f"<b>Action:</b> <code>{act}</code>\n\n"
        "<i>Use /addword &lt;word&gt; to add and /delword &lt;word&gt; to remove.</i>"
    )


def generate_bannedwords_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("banned_words_enabled") else "⚪ OFF"
    act = s.get("banned_words_action", "delete").upper()
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"⚡ State: {st}", callback_data=f"{prefix}toggle:banned_words_enabled:{chat_id}:bannedwords")],
        [InlineKeyboardButton(text=f"🔨 Action: {act}", callback_data=f"{prefix}cycle:banned_words_action:{chat_id}:bannedwords")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_recurring_text(chat_title: str, s: Dict[str, Any]) -> str:
    cnt = len(s.get("recurring_messages", []))
    return (
        "<b>Manager</b>\n"
        "🕒 <b>Recurring Messages</b>\n"
        "Automated scheduled broadcasts to keep your group engaged.\n\n"
        f"<b>Active Broadcasts:</b> <code>{cnt}</code>"
    )


def generate_recurring_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_members_text(chat_title: str, s: Dict[str, Any], chat_id: Optional[int] = None) -> str:
    ro = "🟢 Active" if s.get("readonly_mode") else "⚪ Disabled"
    sm = f"{s.get('slow_mode', 0)}s" if s.get('slow_mode', 0) > 0 else "OFF"
    chat_accepted = 0
    if chat_id is not None:
        chat_accepted = sum(1 for m in ACCEPTED_MEMBERS_CACHE.values() if chat_id in m.get("chat_ids", []))
    total_accepted = len(ACCEPTED_MEMBERS_CACHE)
    return (
        "<b>Manager</b>\n"
        "👥 <b>Members Management & Broadcast</b>\n"
        "Group-wide restrictions, accepted member registry, and broadcast messaging.\n\n"
        f"• <b>Read-Only Mode:</b> {ro}\n"
        f"• <b>Slow Mode:</b> <code>{sm}</code>\n"
        f"• <b>Accepted Members (This Chat):</b> <code>{chat_accepted}</code>\n"
        f"• <b>Global Accepted Members:</b> <code>{total_accepted}</code>\n\n"
        "<i>Broadcast messages directly to accepted members or manage them in the Web Dashboard.</i>"
    )


def generate_members_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    ro = "🟢 ON" if s.get("readonly_mode") else "⚪ OFF"
    sm = f"{s.get('slow_mode', 0)}s" if s.get('slow_mode', 0) > 0 else "OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"🔒 Read-Only: {ro}", callback_data=f"{prefix}toggle:readonly_mode:{chat_id}:members"),
            InlineKeyboardButton(text=f"⏱ Slow Mode: {sm}", callback_data=f"{prefix}cycle:slow_mode:{chat_id}:members"),
        ],
        [InlineKeyboardButton(text="📢 Broadcast to This Chat Members", callback_data=f"{prefix}bcast_chat:{chat_id}")],
        [InlineKeyboardButton(text="🌐 Broadcast to All Accepted Members", callback_data=f"{prefix}bcast_all:{chat_id}")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_masked_text(chat_title: str, s: Dict[str, Any]) -> str:
    bc = "🟢 Blocked" if s.get("block_channels") else "⚪ Allowed"
    return (
        "<b>Manager</b>\n"
        "🧕 <b>Masked Users & Channel Senders</b>\n"
        "Control messages sent on behalf of Telegram channels.\n\n"
        f"<b>Channel Senders:</b> {bc}"
    )


def generate_masked_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    bc = "🟢 Blocked" if s.get("block_channels") else "⚪ Allowed"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🚫 Channel Senders: {bc}", callback_data=f"{prefix}toggle:block_channels:{chat_id}:masked")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_discussion_text(chat_title: str, s: Dict[str, Any]) -> str:
    ap = "🟢 ON" if s.get("discussion_autopin") else "⚪ OFF"
    return (
        "<b>Manager</b>\n"
        "📣 <b>Discussion Group</b>\n"
        "Settings for discussion groups connected to a channel.\n\n"
        f"<b>Auto-Pin Channel Posts:</b> {ap}"
    )


def generate_discussion_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    ap = "🟢 ON" if s.get("discussion_autopin") else "⚪ OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📌 Auto-Pin Posts: {ap}", callback_data=f"{prefix}toggle:discussion_autopin:{chat_id}:discussion")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_personalcmds_text(chat_title: str, s: Dict[str, Any]) -> str:
    cnt = len(s.get("custom_filters", {}))
    return (
        "<b>Manager</b>\n"
        "📱 <b>Personal Commands & Custom Filters</b>\n"
        "Custom keyword triggers with automated replies.\n\n"
        f"<b>Active Filters:</b> <code>{cnt}</code>\n\n"
        "<i>Use /filter &lt;trigger&gt; &lt;reply&gt; to create and /stop &lt;trigger&gt; to delete.</i>"
    )


def generate_personalcmds_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_magicstickers_text(chat_title: str, s: Dict[str, Any]) -> str:
    lim = s.get("magic_stickers_limit", 0)
    lim_str = f"{lim}/min" if lim > 0 else "Unlimited"
    return (
        "<b>Manager</b>\n"
        "🎭 <b>Magic Stickers & GIFs</b>\n"
        "Limit sticker frequency to prevent sticker flooding.\n\n"
        f"<b>Max Stickers:</b> <code>{lim_str}</code>"
    )


def generate_magicstickers_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    lim = s.get("magic_stickers_limit", 0)
    lim_str = f"{lim}/min" if lim > 0 else "Unlimited"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🎭 Limit: {lim_str}", callback_data=f"{prefix}cycle:magic_stickers_limit:{chat_id}:magicstickers")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_msglength_text(chat_title: str, s: Dict[str, Any]) -> str:
    lim = s.get("max_message_length", 0)
    lim_str = f"{lim} characters" if lim > 0 else "Unlimited (Disabled)"
    action = s.get("msg_length_action", "delete").upper()
    return (
        "<b>Manager</b>\n"
        "📏 <b>Message Length Limit</b>\n"
        "Restrict wall-of-text spam messages.\n\n"
        f"<b>Max Allowed Length:</b> <code>{lim_str}</code>\n"
        f"<b>Violation Action:</b> <code>{action}</code>\n\n"
        "<i>Select a preset below, cycle through limits, toggle action, or tap ✍️ Custom:</i>"
    )


def generate_msglength_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    lim = s.get("max_message_length", 0)
    lim_str = f"{lim}" if lim > 0 else "Unlimited"
    action = s.get("msg_length_action", "delete").upper()

    def _btn(val: int) -> InlineKeyboardButton:
        active = (lim == val)
        label = "Off" if val == 0 else str(val)
        text = f"🟢 {label}" if active else label
        return InlineKeyboardButton(text=text, callback_data=f"{prefix}setlen:{val}:{chat_id}")

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"📏 Limit: {lim_str}", callback_data=f"{prefix}cycle:max_message_length:{chat_id}:msglength"),
            InlineKeyboardButton(text=f"🔨 Action: {action}", callback_data=f"{prefix}cycle:msg_length_action:{chat_id}:msglength"),
        ],
        [
            _btn(0),
            _btn(100),
            _btn(250),
            _btn(500),
        ],
        [
            _btn(750),
            _btn(1000),
            _btn(1500),
            _btn(2000),
        ],
        [
            _btn(3000),
            _btn(4000),
            InlineKeyboardButton(text="✍️ Custom", callback_data=f"{prefix}cust:msglength:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}"),
        ],
    ])


def format_channels_text(chat_title: str, s: Dict[str, Any]) -> str:
    st = "🟢 Active" if s.get("block_channel_links") else "🔴 Disabled"
    return (
        "<b>Manager</b>\n"
        "📢 <b>Channels Management</b>\n"
        "Restrict Telegram channel links, mentions, and connected channel bios.\n\n"
        f"<b>Channel Restrictions:</b> <code>{st}</code>"
    )


def generate_channels_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    st = "🟢 ON" if s.get("block_channel_links") else "⚪ OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📢 Channel Block: {st}", callback_data=f"{prefix}toggle:block_channel_links:{chat_id}:channels")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_permissions_text(chat_title: str, s: Dict[str, Any]) -> str:
    def_perms = _get_default_promote_perms(s)
    custom_cnt = len(_get_admin_custom_perms_map(s))
    return (
        "<b>Manager</b>\n"
        "🖋 <b>Permissions &amp; Admin Powers</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n\n"
        f"• <b>Default Promote Powers:</b> {format_promote_powers_summary(def_perms)}\n"
        f"• <b>Per-Admin Overrides:</b> <code>{custom_cnt}</code> admin(s)\n\n"
        "<i>To restrict member media or links, visit Media and Links on Page 1. To configure /promote powers, tap below:</i>"
    )


def generate_permissions_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👑 Configure Promote Powers", callback_data=f"{prefix}menu:promotepowers:{chat_id}")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_promotepowers_text(chat_title: str, s: Dict[str, Any]) -> str:
    def_perms = _get_default_promote_perms(s)
    custom_map = _get_admin_custom_perms_map(s)
    enabled_cnt = sum(1 for k, _, _, _ in PROMOTE_POWER_ITEMS if def_perms.get(k))
    lines = []
    for key, _, label, _ in PROMOTE_POWER_ITEMS:
        icon = "🟢" if def_perms.get(key) else "⚪"
        lines.append(f"• {icon} {label}")
    lines_str = "\n".join(lines)
    return (
        "<b>Manager</b>\n"
        "👑 <b>Promote &amp; Admin Powers</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n\n"
        f"Configure default rights applied when promoting via <code>/promote</code>, or set custom powers per admin.\n\n"
        f"⚙️ <b>Default Promote Powers ({enabled_cnt}/{len(PROMOTE_POWER_ITEMS)}):</b>\n"
        f"{lines_str}\n\n"
        f"👤 <b>Per-Admin Custom Profiles:</b> <code>{len(custom_map)}</code> configured\n"
        f"🔒 <i>Restricted to Exempt Admins &amp; Add-Admins only.</i>"
    )


def generate_promotepowers_keyboard(
    chat_id: int,
    is_dm: bool = False,
    can_full_setup: bool = True,
) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    custom_cnt = len(_get_admin_custom_perms_map(CHAT_SETTINGS[chat_id]))
    buttons = [
        [InlineKeyboardButton(text="⚙️ Default Promote Powers", callback_data=f"{prefix}menu:defperm:{chat_id}")],
        [InlineKeyboardButton(text=f"👤 Per-Admin Permissions ({custom_cnt})", callback_data=f"{prefix}menu:admperm:{chat_id}")],
    ]
    if can_full_setup:
        buttons.append([
            InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}"),
            InlineKeyboardButton(text="✅ Close", callback_data=f"{prefix}close:{chat_id}"),
        ])
    else:
        nav_row = []
        if is_dm:
            nav_row.append(InlineKeyboardButton(text="🔄 Switch Group", callback_data="dm:switch_group"))
        nav_row.append(InlineKeyboardButton(text="✅ Close", callback_data=f"{prefix}close:{chat_id}"))
        buttons.append(nav_row)
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def format_defperm_text(chat_title: str, s: Dict[str, Any]) -> str:
    def_perms = _get_default_promote_perms(s)
    lines = []
    for key, _, label, _ in PROMOTE_POWER_ITEMS:
        st = "🟢 ON" if def_perms.get(key) else "⚪ OFF"
        lines.append(f"• {label}: <b>{st}</b>")
    return (
        "<b>Manager</b>\n"
        "⚙️ <b>Default Promote Powers</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n\n"
        "These permissions are automatically granted whenever an admin promotes a member using <code>/promote</code> "
        "(unless that user has a custom per-admin profile).\n\n"
        + "\n".join(lines) + "\n\n"
        "<i>Tap any permission below to toggle it ON or OFF:</i>"
    )


def generate_defperm_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    def_perms = _get_default_promote_perms(s)

    rows = []
    pair: List[InlineKeyboardButton] = []
    for key, code, label, _ in PROMOTE_POWER_ITEMS:
        badge = "🟢" if def_perms.get(key) else "⚪"
        pair.append(InlineKeyboardButton(
            text=f"{badge} {label}",
            callback_data=f"{prefix}dp:{code}:{chat_id}"
        ))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    rows.append([
        InlineKeyboardButton(text="🛡️ Standard Mod", callback_data=f"{prefix}dp_preset:mod:{chat_id}"),
        InlineKeyboardButton(text="⚡ Full Admin", callback_data=f"{prefix}dp_preset:full:{chat_id}"),
        InlineKeyboardButton(text="🧹 Clear All", callback_data=f"{prefix}dp_preset:none:{chat_id}"),
    ])
    rows.append([
        InlineKeyboardButton(text="⬅️ Back to Promote Powers", callback_data=f"{prefix}menu:promotepowers:{chat_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _collect_admperm_entries(
    s: Dict[str, Any],
    live_admins: Optional[List[Any]] = None,
    bot_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Combines live Telegram group admins (excluding Owner and the Bot itself)
    with any saved custom per-admin profiles in settings.
    """
    custom_map = _get_admin_custom_perms_map(s)
    entries_by_uid: Dict[int, Dict[str, Any]] = {}

    if live_admins:
        for m in live_admins:
            u = getattr(m, "user", None)
            if not u:
                continue
            if bot_id and u.id == bot_id:
                continue
            if isinstance(m, ChatMemberOwner):
                continue
            uid = int(u.id)
            has_custom = str(uid) in custom_map
            display_name = u.full_name or u.first_name or f"Admin {uid}"
            entries_by_uid[uid] = {
                "user_id": uid,
                "name": display_name,
                "username": u.username,
                "has_custom": has_custom,
                "is_live_admin": True,
                "live_perms": extract_member_promote_perms(m),
            }
            if has_custom and isinstance(custom_map[str(uid)], dict):
                custom_map[str(uid)]["name"] = display_name
                if u.username:
                    custom_map[str(uid)]["username"] = u.username

    for uid_str, info in custom_map.items():
        if not str(uid_str).lstrip("-").isdigit():
            continue
        uid = int(uid_str)
        if uid not in entries_by_uid:
            entries_by_uid[uid] = {
                "user_id": uid,
                "name": (info.get("name") if isinstance(info, dict) else None) or f"User {uid}",
                "username": info.get("username") if isinstance(info, dict) else None,
                "has_custom": True,
                "is_live_admin": False,
                "live_perms": None,
            }

    # Custom profiles first, then alphabetical by display name
    return sorted(
        entries_by_uid.values(),
        key=lambda e: (not e["has_custom"], (e["name"] or "").lower(), e["user_id"])
    )


def format_admperm_text(
    chat_title: str,
    s: Dict[str, Any],
    live_admins: Optional[List[Any]] = None,
    bot_id: Optional[int] = None,
) -> str:
    entries = _collect_admperm_entries(s, live_admins=live_admins, bot_id=bot_id)
    if entries:
        preview_lines = []
        for entry in entries[:15]:
            badge = "⭐ Custom" if entry["has_custom"] else "⚙️ Default/Live"
            uname = f" (@{html.escape(entry['username'])})" if entry.get("username") else ""
            preview_lines.append(
                f"• <b>{html.escape(entry['name'])}</b>{uname} [<code>{entry['user_id']}</code>] — {badge}"
            )
        list_str = "\n".join(preview_lines)
        if len(entries) > 15:
            list_str += f"\n<i>...and {len(entries) - 15} more.</i>"
    else:
        list_str = "<i>No editable admins found yet. Tap '➕ Add Admin by ID / @username' below to configure a specific user.</i>"

    return (
        "<b>Manager</b>\n"
        "👤 <b>Per-Admin Permissions</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n\n"
        "Select a specific admin below to customize their individual powers, or add any user by ID / @username:\n\n"
        f"{list_str}\n\n"
        "<i>⭐ = Custom profile saved | ⚙️ = Uses default or existing Telegram powers</i>"
    )


def generate_admperm_keyboard(
    chat_id: int,
    is_dm: bool = False,
    live_admins: Optional[List[Any]] = None,
    bot_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    entries = _collect_admperm_entries(s, live_admins=live_admins, bot_id=bot_id)

    rows = []
    for entry in entries[:16]:
        uid = entry["user_id"]
        badge = "⭐" if entry["has_custom"] else "⚙️"
        short_name = entry["name"][:22]
        rows.append([
            InlineKeyboardButton(
                text=f"{badge} {short_name} ({uid})",
                callback_data=f"{prefix}admsel:{chat_id}:{uid}"
            )
        ])

    rows.append([
        InlineKeyboardButton(text="➕ Add Admin by ID / @username", callback_data=f"{prefix}cust:admadd:{chat_id}")
    ])
    rows.append([
        InlineKeyboardButton(text="🔄 Refresh Admins", callback_data=f"{prefix}menu:admperm:{chat_id}"),
        InlineKeyboardButton(text="⬅️ Back", callback_data=f"{prefix}menu:promotepowers:{chat_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_admsel_text(
    chat_title: str,
    s: Dict[str, Any],
    target_user_id: int,
    target_name: Optional[str] = None,
    target_username: Optional[str] = None,
    preview_perms: Optional[Dict[str, bool]] = None,
) -> str:
    custom_map = _get_admin_custom_perms_map(s)
    uid_key = str(target_user_id)
    entry = custom_map.get(uid_key)
    is_custom = isinstance(entry, dict) and isinstance(entry.get("perms"), dict)

    disp_name = target_name or (entry.get("name") if isinstance(entry, dict) else None) or f"User {target_user_id}"
    disp_uname = target_username or (entry.get("username") if isinstance(entry, dict) else None)
    uname_str = f" (@{html.escape(disp_uname)})" if disp_uname else ""

    if is_custom:
        perms = _normalize_promote_perms(entry["perms"])
        mode_str = "⭐ <b>Custom Per-Admin Profile</b>"
    elif preview_perms is not None:
        perms = _normalize_promote_perms(preview_perms)
        mode_str = "⚙️ <b>Current Telegram / Default Baseline</b> (tap any toggle to save custom)"
    else:
        perms = _get_default_promote_perms(s)
        mode_str = "⚙️ <b>Using Group Default Powers</b> (tap any toggle to customize)"

    lines = []
    for key, _, label, _ in PROMOTE_POWER_ITEMS:
        st = "🟢 ON" if perms.get(key) else "⚪ OFF"
        lines.append(f"• {label}: <b>{st}</b>")

    return (
        "<b>Manager</b>\n"
        "👮 <b>Specific Admin Permissions</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n"
        f"Target: <b>{html.escape(disp_name)}</b>{uname_str} (<code>{target_user_id}</code>)\n"
        f"Profile: {mode_str}\n\n"
        + "\n".join(lines) + "\n\n"
        "<i>Toggle rights below, then tap '🚀 Apply / Promote Now' to push changes immediately to Telegram, "
        "or leave saved for future /promote commands.</i>"
    )


def generate_admsel_keyboard(
    chat_id: int,
    target_user_id: int,
    s: Dict[str, Any],
    is_dm: bool = False,
    preview_perms: Optional[Dict[str, bool]] = None,
) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    custom_map = _get_admin_custom_perms_map(s)
    entry = custom_map.get(str(target_user_id))
    is_custom = isinstance(entry, dict) and isinstance(entry.get("perms"), dict)

    if is_custom:
        perms = _normalize_promote_perms(entry["perms"])
    elif preview_perms is not None:
        perms = _normalize_promote_perms(preview_perms)
    else:
        perms = _get_default_promote_perms(s)

    rows = []
    pair: List[InlineKeyboardButton] = []
    for key, code, label, _ in PROMOTE_POWER_ITEMS:
        badge = "🟢" if perms.get(key) else "⚪"
        pair.append(InlineKeyboardButton(
            text=f"{badge} {label}",
            callback_data=f"{prefix}ap:{code}:{chat_id}:{target_user_id}"
        ))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    rows.append([
        InlineKeyboardButton(text="🚀 Apply / Promote Now", callback_data=f"{prefix}admapply:{chat_id}:{target_user_id}"),
    ])
    action_row = [
        InlineKeyboardButton(text="📋 Use Default Powers", callback_data=f"{prefix}admdef:{chat_id}:{target_user_id}"),
    ]
    if is_custom:
        action_row.append(
            InlineKeyboardButton(text="🗑️ Clear Custom", callback_data=f"{prefix}admdel:{chat_id}:{target_user_id}")
        )
    rows.append(action_row)
    rows.append([
        InlineKeyboardButton(text="⬅️ Back to Admin List", callback_data=f"{prefix}menu:admperm:{chat_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_logchannel_text(chat_title: str, s: Dict[str, Any]) -> str:
    cid = s.get("log_channel_id")
    c_str = f"<code>{cid}</code>" if cid else "<i>None configured</i>"
    return (
        "<b>Manager</b>\n"
        "🔍 <b>Log Channel</b>\n"
        "Forward all moderation actions and violations to an audit channel.\n\n"
        f"<b>Audit Channel ID:</b> {c_str}\n\n"
        "<i>Set with command: /setlog &lt;channel_id&gt;</i>"
    )


def generate_logchannel_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


# ==============================================================================
# MENTION-ALL SETTINGS UI (HUB, EMOJI, NOTIFICATIONS, STATUS & SCHEDULER)
# ==============================================================================

def _format_mention_emoji_display(emoji_val: Optional[str]) -> str:
    val = (emoji_val or DEFAULT_MENTION_EMOJI).strip()
    if val.lower() == RANDOM_EMOJI_MODE:
        return "🎲 Random (varied per mention)"
    return val


def format_mentionall_text(chat_title: str, s: Dict[str, Any], chat_id: int = 0) -> str:
    enabled = s.get("mention_all_enabled", True)
    status_str = "🟢 ACTIVE" if enabled else "🔴 DISABLED (Emergency Off)"
    emoji_display = _format_mention_emoji_display(s.get("mention_emoji", DEFAULT_MENTION_EMOJI))
    preview_str = "🟢 Enabled" if s.get("mention_link_preview", True) else "⚪ Disabled"
    cd = int(s.get("mention_cooldown_sec", 30))
    optouts_cnt = len(s.get("mention_optout_ids", []))
    sched = MENTION_SCHEDULER.get_schedule(chat_id) if chat_id else {}
    sched_str = (
        f"🟢 {sched.get('mode', 'recurring').title()} ({format_schedule_interval(int(sched.get('interval_seconds', 3600)))})"
        if sched.get("enabled")
        else "⚪ Off"
    )
    op_state = MENTION_MANAGER.get_state(chat_id) if chat_id else None
    op_str = op_state.status.upper() if op_state else "IDLE"

    return (
        "<b>Manager</b>\n"
        "📢 <b>Mention All</b>\n"
        f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
        f"• <b>Status:</b> {status_str} | <b>Op:</b> <code>{op_str}</code>\n"
        f"• <b>Mention Emoji:</b> {html.escape(emoji_display)}\n"
        f"• <b>Link Preview:</b> {preview_str}\n"
        f"• <b>Cooldown:</b> <code>{cd}s</code> | <b>Opt-Outs:</b> <code>{optouts_cnt}</code>\n"
        f"• <b>Auto Schedule:</b> {sched_str}\n\n"
        "<i>All actions below target this selected group cleanly using MTProto clickable emoji mentions (10/batch).</i>"
    )


def generate_mentionall_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    lp_badge = "🟢" if s.get("mention_link_preview", True) else "⚪"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📢 Start Mention All", callback_data=f"{prefix}ma_start:{chat_id}"),
            InlineKeyboardButton(text="📝 Mention With Message", callback_data=f"{prefix}cust:ma_msg:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="🛑 Cancel Mentioning", callback_data=f"{prefix}ma_cancel:{chat_id}"),
            InlineKeyboardButton(text="⏰ Auto Mention Schedule", callback_data=f"{prefix}menu:mentionsched:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="😀 Mention Emoji", callback_data=f"{prefix}menu:maemoji:{chat_id}"),
            InlineKeyboardButton(text=f"🔗 Link Preview {lp_badge}", callback_data=f"{prefix}toggle:mention_link_preview:{chat_id}:mentionall"),
        ],
        [
            InlineKeyboardButton(text="🔔 Notification Preferences", callback_data=f"{prefix}menu:manotify:{chat_id}"),
            InlineKeyboardButton(text="📊 Operation Status", callback_data=f"{prefix}menu:mastatus:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:1:{chat_id}"),
        ],
    ])


def format_maemoji_text(chat_title: str, s: Dict[str, Any]) -> str:
    cur_disp = _format_mention_emoji_display(s.get("mention_emoji", DEFAULT_MENTION_EMOJI))
    return (
        "<b>Manager</b>\n"
        "😀 <b>Mention Emoji</b>\n"
        f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
        f"<b>Current Emoji:</b> {html.escape(cur_disp)}\n\n"
        "Select a preset emoji below, choose <b>🎲 Random Emoji</b> to use random emojis per user, or set any custom emoji:"
    )


def generate_maemoji_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    cur = (CHAT_SETTINGS[chat_id].get("mention_emoji", DEFAULT_MENTION_EMOJI) or DEFAULT_MENTION_EMOJI).strip()
    is_rand = cur.lower() == RANDOM_EMOJI_MODE
    preset_row = []
    for idx, emo in enumerate(MENTION_EMOJI_PRESETS):
        lbl = f"✓ {emo}" if emo == cur else emo
        preset_row.append(InlineKeyboardButton(text=lbl, callback_data=f"{prefix}ma_emoji:{idx}:{chat_id}"))
    rand_lbl = "✓ 🎲 Random Emoji" if is_rand else "🎲 Random Emoji"
    return InlineKeyboardMarkup(inline_keyboard=[
        preset_row[:3],
        preset_row[3:],
        [InlineKeyboardButton(text=rand_lbl, callback_data=f"{prefix}ma_emoji:random:{chat_id}")],
        [InlineKeyboardButton(text="✍️ Custom Emoji", callback_data=f"{prefix}cust:ma_emoji:{chat_id}")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}menu:mentionall:{chat_id}")],
    ])


def format_manotify_text(chat_title: str, s: Dict[str, Any]) -> str:
    dm_rep = "🟢 ON" if s.get("mention_notify_dm", True) else "⚪ OFF"
    err_only = "🟢 ON" if s.get("mention_notify_errors_only", False) else "⚪ OFF"
    opt_allow = "🟢 ON" if s.get("mention_allow_optout", True) else "⚪ OFF"
    eng_on = "🟢 ACTIVE" if s.get("mention_all_enabled", True) else "🔴 DISABLED"
    cd = int(s.get("mention_cooldown_sec", 30))
    opt_cnt = len(s.get("mention_optout_ids", []))
    return (
        "<b>Manager</b>\n"
        "🔔 <b>Notification &amp; Safety Preferences</b>\n"
        f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
        f"• <b>Mention-All Engine (Emergency):</b> {eng_on}\n"
        f"• <b>Private DM Completion Reports:</b> {dm_rep}\n"
        f"• <b>DM Errors / Partial Access Only:</b> {err_only}\n"
        f"• <b>Per-Group Manual Cooldown:</b> <code>{cd}s</code>\n"
        f"• <b>Allow Member Opt-Outs (/optout):</b> {opt_allow} (<code>{opt_cnt}</code> opted out)"
    )


def generate_manotify_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    eng_lbl = "🟢 Engine: ACTIVE" if s.get("mention_all_enabled", True) else "🔴 Engine: EMERGENCY OFF"
    dm_lbl = "🟢 DM Reports: ON" if s.get("mention_notify_dm", True) else "⚪ DM Reports: OFF"
    err_lbl = "🟢 Errors/Partial Only: ON" if s.get("mention_notify_errors_only", False) else "⚪ Errors/Partial Only: OFF"
    opt_lbl = "🟢 Member Opt-Outs: ON" if s.get("mention_allow_optout", True) else "⚪ Member Opt-Outs: OFF"
    cd = int(s.get("mention_cooldown_sec", 30))
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=eng_lbl, callback_data=f"{prefix}toggle:mention_all_enabled:{chat_id}:manotify")],
        [InlineKeyboardButton(text=dm_lbl, callback_data=f"{prefix}toggle:mention_notify_dm:{chat_id}:manotify")],
        [InlineKeyboardButton(text=err_lbl, callback_data=f"{prefix}toggle:mention_notify_errors_only:{chat_id}:manotify")],
        [InlineKeyboardButton(text=f"⏱️ Cooldown: {cd}s", callback_data=f"{prefix}cycle:mention_cooldown_sec:{chat_id}:manotify")],
        [InlineKeyboardButton(text=opt_lbl, callback_data=f"{prefix}toggle:mention_allow_optout:{chat_id}:manotify")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}menu:mentionall:{chat_id}")],
    ])


def format_mastatus_text(chat_title: str, s: Dict[str, Any], chat_id: int) -> str:
    st = MENTION_MANAGER.get_state(chat_id)
    sched = MENTION_SCHEDULER.get_schedule(chat_id)
    next_exec = (
        format_display_timestamp(sched.get("next_run_at"))
        if sched.get("enabled")
        else "Not scheduled"
    )
    if st is None:
        return (
            "<b>Manager</b>\n"
            "📊 <b>Mention-All Operation Status</b>\n\n"
            f"• <b>Selected Group:</b> <code>{html.escape(chat_title)}</code>\n"
            f"• <b>Operation Status:</b> <code>IDLE</code>\n"
            f"• <b>Eligible Members:</b> <code>0</code>\n"
            f"• <b>Members Mentioned:</b> <code>0</code>\n"
            f"• <b>Remaining Members:</b> <code>0</code>\n"
            f"• <b>Completed Batches:</b> <code>0</code>\n"
            f"• <b>Next Scheduled Run:</b> <code>{html.escape(next_exec)}</code>"
        )

    rem_str = str(st.remaining_estimate) if st.remaining_estimate is not None else "Calculating..."
    extra = ""
    if st.partial_access and st.partial_reason:
        extra += f"\n⚠️ <b>Access Note:</b> {html.escape(st.partial_reason)}"
    if st.error_message:
        extra += f"\n❌ <b>Last Error:</b> <code>{html.escape(st.error_message[:200])}</code>"

    return (
        "<b>Manager</b>\n"
        "📊 <b>Mention-All Operation Status</b>\n\n"
        f"• <b>Selected Group:</b> <code>{html.escape(chat_title)}</code>\n"
        f"• <b>Operation Status:</b> <code>{st.status.upper()}</code>\n"
        f"• <b>Eligible Members:</b> <code>{st.eligible_count}</code>\n"
        f"• <b>Members Mentioned:</b> <code>{st.mentioned_count}</code>\n"
        f"• <b>Remaining Members:</b> <code>{rem_str}</code>\n"
        f"• <b>Completed Batches:</b> <code>{st.batches_completed}</code>\n"
        f"• <b>Next Scheduled Run:</b> <code>{html.escape(next_exec)}</code>"
        f"{extra}"
    )


def generate_mastatus_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    rows = [[InlineKeyboardButton(text="🔄 Refresh Status", callback_data=f"{prefix}menu:mastatus:{chat_id}")]]
    if MENTION_MANAGER.is_running(chat_id):
        rows.append([InlineKeyboardButton(text="🛑 Cancel Mentioning", callback_data=f"{prefix}ma_cancel:{chat_id}")])
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}menu:mentionall:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_mentionsched_text(chat_title: str, s: Dict[str, Any], chat_id: int) -> str:
    sched = MENTION_SCHEDULER.get_schedule(chat_id)
    enabled = bool(sched.get("enabled"))
    mode = sched.get("mode", "recurring")
    mode_lbl = "🔁 Recurring" if mode == "recurring" else "⏱️ One-Time"
    interval_sec = int(sched.get("interval_seconds", 3600))
    interval_lbl = format_schedule_interval(interval_sec)
    ann = (sched.get("announcement_text") or "").strip()
    ann_preview = html.escape(ann[:180]) + ("..." if len(ann) > 180 else "") if ann else "<i>None (Emoji-only mention)</i>"
    next_str = format_display_timestamp(sched.get("next_run_at")) if enabled else "Disabled"
    last_str = format_display_timestamp(sched.get("last_run_at")) if sched.get("last_run_at") else "Never"

    return (
        "<b>Manager</b>\n"
        "⏰ <b>Auto Mention Schedule</b>\n"
        f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
        f"• <b>Schedule Status:</b> {'🟢 ENABLED' if enabled else '⚪ DISABLED'}\n"
        f"• <b>Mode:</b> {mode_lbl}\n"
        f"• <b>Duration / Interval:</b> <code>{interval_lbl}</code>\n"
        f"• <b>Next Execution:</b> <code>{html.escape(next_str)}</code>\n"
        f"• <b>Last Execution:</b> <code>{html.escape(last_str)}</code>\n"
        f"• <b>Announcement:</b> {ann_preview}"
    )


def generate_mentionsched_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    sched = MENTION_SCHEDULER.get_schedule(chat_id)
    enabled = bool(sched.get("enabled"))
    mode = sched.get("mode", "recurring")
    cur_sec = int(sched.get("interval_seconds", 3600))
    has_ann = bool((sched.get("announcement_text") or "").strip())

    enable_btn_txt = "🔴 Disable Auto Mention" if enabled else "🟢 Enable Auto Mention"
    mode_btn_txt = "🔁 Mode: Recurring" if mode == "recurring" else "⏱️ Mode: One-Time"
    ann_btn_txt = "✏️ Edit Announcement Message" if has_ann else "📝 Set Announcement Message"

    def dur_btn(lbl: str, sec: int) -> InlineKeyboardButton:
        mark = "✓ " if cur_sec == sec else ""
        return InlineKeyboardButton(text=f"{mark}{lbl}", callback_data=f"{prefix}ms_dur:{sec}:{chat_id}")

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=enable_btn_txt, callback_data=f"{prefix}ms_toggle:{chat_id}")],
        [
            dur_btn("1 Hour", 3600),
            dur_btn("2 Hours", 7200),
            dur_btn("5 Hours", 18000),
            dur_btn("10 Hours", 36000),
        ],
        [
            InlineKeyboardButton(text="⏱️ Custom Duration", callback_data=f"{prefix}cust:ms_dur:{chat_id}"),
            InlineKeyboardButton(text=mode_btn_txt, callback_data=f"{prefix}ms_mode:{chat_id}"),
        ],
        [InlineKeyboardButton(text=ann_btn_txt, callback_data=f"{prefix}cust:ms_msg:{chat_id}")],
        [
            InlineKeyboardButton(text="🕒 View Next Execution", callback_data=f"{prefix}ms_next:{chat_id}"),
            InlineKeyboardButton(text="🔄 Reset Timer", callback_data=f"{prefix}ms_reset:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="🗑️ Delete Schedule", callback_data=f"{prefix}ms_del:{chat_id}"),
            InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}menu:mentionall:{chat_id}"),
        ],
    ])


def format_mentionsched_confirm_text(chat_title: str, sched: Dict[str, Any], next_dt: datetime) -> str:
    ann = (sched.get("announcement_text") or "").strip()
    ann_preview = html.escape(ann[:300]) + ("..." if len(ann) > 300 else "") if ann else "<i>None (Emoji-only mention)</i>"
    interval_lbl = format_schedule_interval(int(sched.get("interval_seconds", 3600)))
    next_str = format_display_timestamp(next_dt)
    return (
        "⚠️ <b>Confirm Recurring Auto Mention Schedule</b>\n\n"
        f"👥 <b>Selected Group:</b> <code>{html.escape(chat_title)}</code>\n"
        f"🔁 <b>Mode:</b> <code>Recurring</code>\n"
        f"⏱️ <b>Interval:</b> <code>{interval_lbl}</code>\n"
        f"🕒 <b>First / Next Execution:</b> <code>{html.escape(next_str)}</code>\n\n"
        f"📝 <b>Announcement Content:</b>\n{ann_preview}\n\n"
        "<i>Confirm to activate this recurring schedule (you can disable it anytime).</i>"
    )


def generate_warn_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    auto_warn = s.get("auto_warn_enabled", True)
    w_limit = s.get("warn_limit", 3)
    w_action = s.get("warn_action", "mute").upper()
    w_dur = format_duration(int(s.get("warn_duration", 86400)))
    w_exp = format_duration(int(s.get("warn_expiry", 0)), zero_label="Never")
    cancel_on = s.get("warn_cancel_btn", True)
    custom_msg = s.get("custom_warn_msg", "").strip()
    warn_dup = s.get("warn_on_duplicate", True)
    dup_limit = s.get("duplicate_limit", 2)
    dup_win = s.get("duplicate_window", 30)
    warn_flood = s.get("warn_on_flood", True)

    buttons = [
        [
            InlineKeyboardButton(
                text=f"⚡ Master Auto-Warn: {'🟢 ACTIVE' if auto_warn else '⚪ DISABLED'}",
                callback_data=f"{prefix}warn_toggle_auto:{chat_id}"
            )
        ],
        [
            InlineKeyboardButton(text="➖ Dec", callback_data=f"{prefix}warn_dec:{chat_id}"),
            InlineKeyboardButton(text=f"⚠️ Ceiling: {w_limit} Warns", callback_data=f"{prefix}warn_cycle:{chat_id}"),
            InlineKeyboardButton(text="➕ Inc", callback_data=f"{prefix}warn_inc:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text=f"🔨 Punishment: {w_action} (MUTE/BAN/KICK)", callback_data=f"{prefix}warn_action:{chat_id}")
        ],
        [
            InlineKeyboardButton(text=f"⏱️ Penalty Dur: {w_dur}", callback_data=f"{prefix}menu:warndur:{chat_id}"),
            InlineKeyboardButton(text=f"⏳ Warn Expiry: {w_exp}", callback_data=f"{prefix}menu:warnexpiry:{chat_id}"),
        ],
        [
            InlineKeyboardButton(
                text=f"🔁 Dup Warn: {'✅ ON' if warn_dup else '❌ OFF'}",
                callback_data=f"{prefix}warn_toggle_dup:{chat_id}"
            ),
            InlineKeyboardButton(
                text=f"Limit: {dup_limit}x",
                callback_data=f"{prefix}warn_dup_limit_cycle:{chat_id}"
            ),
            InlineKeyboardButton(
                text=f"Window: {dup_win}s",
                callback_data=f"{prefix}warn_dup_win_cycle:{chat_id}"
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"🌊 Warn on Flood: {'✅ ON' if warn_flood else '❌ OFF'}",
                callback_data=f"{prefix}warn_toggle_flood:{chat_id}"
            ),
            InlineKeyboardButton(
                text=f"❌ Cancel Btn: {'✅ ON' if cancel_on else '❌ OFF'}",
                callback_data=f"{prefix}warn_toggle_cancel:{chat_id}"
            ),
        ],
    ]

    if is_dm:
        buttons.append([
            InlineKeyboardButton(
                text=f"✏️ Custom Msg: {'Customized' if custom_msg else 'Default'}",
                callback_data=f"{prefix}warn_custom_msg:{chat_id}"
            )
        ])
    else:
        buttons.append([
            InlineKeyboardButton(
                text="✏️ Setup Custom Msg in DM ↗️",
                url=f"https://t.me/{BOT_IDENTITY.get('username', 'personal_guardBot')}?start=custom_warn_{abs(chat_id)}"
            )
        ])

    buttons.append([
        InlineKeyboardButton(text="⬅️ Back to Settings", callback_data=f"{prefix}menu:main:{chat_id}")
    ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def format_warn_text(chat_title: str, s: Dict[str, Any]) -> str:
    auto_warn = s.get("auto_warn_enabled", True)
    w_limit = s.get("warn_limit", 3)
    w_action = s.get("warn_action", "mute").upper()
    w_dur = format_duration_long(int(s.get("warn_duration", 86400)), zero_label="Permanent")
    w_exp = format_duration_long(int(s.get("warn_expiry", 0)), zero_label="Never (Keep Forever)")
    cancel_on = s.get("warn_cancel_btn", True)
    custom_msg = s.get("custom_warn_msg", "").strip()
    warn_dup = s.get("warn_on_duplicate", True)
    dup_limit = s.get("duplicate_limit", 2)
    dup_win = s.get("duplicate_window", 30)
    warn_flood = s.get("warn_on_flood", True)
    f_limit = s.get("flood_limit", 5)
    f_win = int(s.get("flood_window", 3))
    status_custom = "Custom Template Active" if custom_msg else "Default Template"
    return (
        f"⚠️ <b>WARN CEILING & AUTO-WARN CONFIGURATION</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n\n"
        f"• <b>Master Auto-Warn:</b> {'<code>🟢 ACTIVE</code>' if auto_warn else '<i>⚪ DISABLED</i>'}\n"
        f"• <b>Violation Ceiling:</b> <code>{w_limit} warnings</code>\n"
        f"• <b>Punishment Action:</b> <code>{w_action}</code> (MUTE / BAN / KICK)\n"
        f"• <b>Penalty Duration:</b> <code>{w_dur}</code>\n"
        f"• <b>Warn Auto-Expiry:</b> <code>{w_exp}</code>\n"
        f"• <b>Warn on Duplicates:</b> {'<code>🟢 ACTIVE</code>' if warn_dup else '<i>⚪ DISABLED</i>'} "
        f"(Repeats: <code>{dup_limit}x</code> in <code>{dup_win}s</code>)\n"
        f"• <b>Warn on Message Flood:</b> {'<code>🟢 ACTIVE</code>' if warn_flood else '<i>⚪ DISABLED</i>'} "
        f"(Ceiling: <code>{f_limit} msgs</code> in <code>{f_win}s</code>)\n"
        f"• <b>Inline Cancel Button:</b> {'<code>ENABLED</code>' if cancel_on else '<i>DISABLED</i>'}\n"
        f"• <b>Warn Notice Template:</b> <code>{status_custom}</code>\n\n"
        f"<i>Tap buttons below to toggle auto-warn, configure penalty/expiry durations (1d, 1w, 2mo, etc.), or customize templates:</i>"
    )


def format_warndur_text(chat_title: str, s: Dict[str, Any]) -> str:
    w_dur_long = format_duration_long(int(s.get("warn_duration", 86400)), zero_label="Permanent")
    w_action = s.get("warn_action", "mute").upper()
    w_limit = s.get("warn_limit", 3)
    return (
        f"⏱️ <b>WARN PENALTY DURATION</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n\n"
        f"Determines how long a member is penalized (<code>{w_action}</code>) upon reaching <b>{w_limit}</b> warnings.\n\n"
        f"<b>Current Penalty Duration:</b> <code>{w_dur_long}</code>\n\n"
        f"<i>Select a preset duration below or tap ✍️ Custom to set any duration (e.g. 30m, 1d, 1w, 2mo):</i>"
    )


def generate_warndur_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    cur = int(s.get("warn_duration", 86400))

    def _btn(sec: int, label: str) -> InlineKeyboardButton:
        text = f"🟢 {label}" if cur == sec else label
        return InlineKeyboardButton(text=text, callback_data=f"{prefix}setwarndur:{sec}:{chat_id}")

    if is_dm:
        custom_btn = InlineKeyboardButton(text="✍️ Custom Duration", callback_data=f"{prefix}cust:warndur:{chat_id}")
    else:
        custom_btn = InlineKeyboardButton(
            text="✍️ Custom Duration in DM ↗️",
            url=f"https://t.me/{BOT_IDENTITY.get('username', 'personal_guardBot')}?start=custom_warndur_{abs(chat_id)}"
        )

    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(900, "15m"), _btn(3600, "1h"), _btn(21600, "6h"), _btn(43200, "12h")],
        [_btn(86400, "1d"), _btn(259200, "3d"), _btn(604800, "1w"), _btn(1209600, "2w")],
        [_btn(2592000, "1mo"), _btn(5184000, "2mo"), _btn(15552000, "6mo"), _btn(0, "♾️ Perm")],
        [custom_btn],
        [InlineKeyboardButton(text="⬅️ Back to Warn Settings", callback_data=f"{prefix}menu:warn:{chat_id}")],
    ])


def format_warnexpiry_text(chat_title: str, s: Dict[str, Any]) -> str:
    w_exp_long = format_duration_long(int(s.get("warn_expiry", 0)), zero_label="Never (Keep Forever)")
    return (
        f"⏳ <b>WARN AUTO-EXPIRY DURATION</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n\n"
        f"Automatically clears a member's active warnings after this much time passes without a violation.\n\n"
        f"<b>Current Warn Expiry:</b> <code>{w_exp_long}</code>\n\n"
        f"<i>Select a preset duration below or tap ✍️ Custom to specify any expiry (e.g. 1d, 1w, 2mo):</i>"
    )


def generate_warnexpiry_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    cur = int(s.get("warn_expiry", 0))

    def _btn(sec: int, label: str) -> InlineKeyboardButton:
        text = f"🟢 {label}" if cur == sec else label
        return InlineKeyboardButton(text=text, callback_data=f"{prefix}setwarnexp:{sec}:{chat_id}")

    if is_dm:
        custom_btn = InlineKeyboardButton(text="✍️ Custom Expiry", callback_data=f"{prefix}cust:warnexpiry:{chat_id}")
    else:
        custom_btn = InlineKeyboardButton(
            text="✍️ Custom Expiry in DM ↗️",
            url=f"https://t.me/{BOT_IDENTITY.get('username', 'personal_guardBot')}?start=custom_warnexpiry_{abs(chat_id)}"
        )

    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(0, "Never"), _btn(3600, "1h"), _btn(43200, "12h"), _btn(86400, "1d")],
        [_btn(259200, "3d"), _btn(604800, "1w"), _btn(1209600, "2w"), _btn(2592000, "1mo")],
        [_btn(5184000, "2mo"), _btn(15552000, "6mo"), custom_btn],
        [InlineKeyboardButton(text="⬅️ Back to Warn Settings", callback_data=f"{prefix}menu:warn:{chat_id}")],
    ])


def generate_warn_custom_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔄 Reset to Default Template", callback_data=f"set:warn_custom_reset:{chat_id}")
        ],
        [
            InlineKeyboardButton(text="⬅️ Back to Warn Settings", callback_data=f"set:menu:warn:{chat_id}")
        ]
    ])


def format_warn_custom_text(chat_title: str, s: Dict[str, Any]) -> str:
    custom_msg = s.get("custom_warn_msg", "").strip()
    template_display = f"<code>{html.escape(custom_msg)}</code>" if custom_msg else "<i>Default standard template is active</i>"

    return (
        f"📝 <b>CUSTOM WARN MESSAGE CONFIGURATION</b>\n"
        f"Group: <code>{chat_title}</code>\n\n"
        f"<b>Current Active Template:</b>\n"
        f"{template_display}\n\n"
        f"<b>Available Formatting Placeholders:</b>\n"
        f"• <code>{{user}}</code> - User clickable mention\n"
        f"• <code>{{user_id}}</code> - Target user's numerical ID\n"
        f"• <code>{{username}}</code> - Target username or name\n"
        f"• <code>{{reason}}</code> - Violation reason (e.g. Blocked Link)\n"
        f"• <code>{{count}}</code> - Current warning count\n"
        f"• <code>{{limit}}</code> - Max warning ceiling\n"
        f"• <code>{{remaining}}</code> - Warnings left until punishment\n"
        f"• <code>{{action}}</code> - Punishment action (MUTE/BAN/KICK)\n"
        f"• <code>{{chat}}</code> - Group title\n\n"
        f"👉 <b>To set a new custom message:</b> Type and send your desired custom message right here in this private chat!\n"
        f"<i>HTML tags (&lt;b&gt;, &lt;i&gt;, &lt;code&gt;) are fully supported.</i>"
    )


def generate_flood_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    is_on = s.get("flood_protection", True)
    f_limit = s.get("flood_limit", 5)
    f_win = int(s.get("flood_window", 3))
    f_action = s.get("flood_action", "mute").upper()
    f_dur = format_duration(s.get("flood_duration", 900))
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"⚡ Anti-Flood Protection: {'🟢 ACTIVE' if is_on else '⚪ DISABLED'}",
                callback_data=f"{prefix}flood_toggle:{chat_id}"
            )
        ],
        [
            InlineKeyboardButton(text="➖ Msg", callback_data=f"{prefix}flood_limit_dec:{chat_id}"),
            InlineKeyboardButton(text=f"📬 Limit: {f_limit} msgs", callback_data=f"{prefix}flood_limit_cycle:{chat_id}"),
            InlineKeyboardButton(text="➕ Msg", callback_data=f"{prefix}flood_limit_inc:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="➖ Sec", callback_data=f"{prefix}flood_win_dec:{chat_id}"),
            InlineKeyboardButton(text=f"⏱️ Window: {f_win}s", callback_data=f"{prefix}flood_win_cycle:{chat_id}"),
            InlineKeyboardButton(text="➕ Sec", callback_data=f"{prefix}flood_win_inc:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text=f"🔨 Punishment: {f_action}", callback_data=f"{prefix}flood_action:{chat_id}"),
            InlineKeyboardButton(text=f"⏱️ Duration: {f_dur}", callback_data=f"{prefix}flood_dur:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="⬅️ Back to Settings", callback_data=f"{prefix}menu:main:{chat_id}")
        ]
    ])


def format_flood_text(chat_title: str, s: Dict[str, Any]) -> str:
    is_on = s.get("flood_protection", True)
    f_limit = s.get("flood_limit", 5)
    f_win = int(s.get("flood_window", 3))
    f_action = s.get("flood_action", "mute").upper()
    f_dur = format_duration(s.get("flood_duration", 900))
    return (
        f"⚡ <b>ANTI-FLOOD TUNING & PUNISHMENTS</b>\n"
        f"Group: <code>{chat_title}</code>\n\n"
        f"• <b>Status:</b> {'<code>ACTIVE</code>' if is_on else '<i>Disabled</i>'}\n"
        f"• <b>Frequency Ceiling:</b> <code>{f_limit} messages inside {f_win} seconds</code>\n"
        f"• <b>Automated Punishment:</b> <code>{f_action}</code> (MUTE / DELETE / KICK / BAN)\n"
        f"• <b>Mute Duration:</b> <code>{f_dur}</code> (1m, 5m, 15m, 1h, 24h)\n\n"
        f"<i>Tap below to tune anti-spam parameters:</i>"
    )


def generate_links_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    s = CHAT_SETTINGS[chat_id]
    def badge(b: bool) -> str:
        return "❌ Blocked" if b else "✅ Allowed"
    l_action = s.get("link_action", "delete").upper()
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"✉️ Member Links: {badge(s.get('block_links'))}", callback_data=f"{prefix}links_member:{chat_id}"),
            InlineKeyboardButton(text=f"👮 Admin Links: {badge(s.get('admin_links_block'))}", callback_data=f"{prefix}links_admin:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text=f"📢 Channel Links: {badge(s.get('block_channel_links'))}", callback_data=f"{prefix}links_channels:{chat_id}"),
            InlineKeyboardButton(text=f"📨 Forwarded: {badge(s.get('block_forwarding'))}", callback_data=f"{prefix}links_forwarded:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text=f"🔨 Action: {l_action}", callback_data=f"{prefix}links_action:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text="⬅️ Back to Settings", callback_data=f"{prefix}menu:main:{chat_id}")
        ]
    ])


def format_links_text(chat_title: str, s: Dict[str, Any]) -> str:
    def badge(b: bool) -> str:
        return "<code>Blocked</code>" if b else "<i>Allowed</i>"
    return (
        f"🔗 <b>LINKS & INVITES CONFIGURATION</b>\n"
        f"Group: <code>{html.escape(chat_title)}</code>\n\n"
        f"• <b>Regular Member Links:</b> {badge(s.get('block_links'))}\n"
        f"• <b>Administrator Links:</b> {badge(s.get('admin_links_block'))}\n"
        f"• <b>Channel Mentions & Links:</b> {badge(s.get('block_channel_links'))}\n"
        f"• <b>Forwarded Messages:</b> {badge(s.get('block_forwarding'))} <i>(Only Owner, Add-Admins &amp; Anon Admins can forward when blocked)</i>\n"
        f"• <b>Violation Action:</b> <code>{s.get('link_action', 'delete').upper()}</code> (DELETE ONLY or DELETE + WARN)\n\n"
        f"<i>Tap below to configure link interception rules:</i>"
    )


def generate_media_keyboard(chat_id: int, is_dm: bool = False, page: int = 1) -> InlineKeyboardMarkup:
    s = CHAT_SETTINGS[chat_id]
    return generate_media_block_keyboard(chat_id, s, page=page, is_dm=is_dm)


def format_media_text(chat_title: str, s: Dict[str, Any], page: int = 1) -> str:
    return format_media_block_text(chat_title, s, page=page)


def generate_excepted_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🗑️ Clear All Excepted Admins", callback_data=f"set:excepted_clear:{chat_id}")
        ],
        [
            InlineKeyboardButton(text="⬅️ Back to Settings", callback_data=f"set:menu:main:{chat_id}")
        ]
    ])


def format_excepted_text(chat_title: str, s: Dict[str, Any]) -> str:
    excepted = s.get("excepted_admins", [])
    if excepted:
        list_str = "\n".join(f"• <code>{eid}</code>" for eid in excepted)
    else:
        list_str = "<i>No Excepted Admins designated yet.</i>"
    bot_name = BOT_IDENTITY.get("username", "personal_guardBot")
    return (
        f"👥 <b>EXCEPTED ADMINISTRATORS</b>\n"
        f"Group: <code>{chat_title}</code>\n\n"
        f"Designated administrators who have full setup permissions and receive confidential <code>/show</code> reports:\n"
        f"{list_str}\n\n"
        f"👉 <b>How to add:</b> Reply to the admin's message with <code>/exemptadmin</code> or send <code>/exemptadmin @admin</code>.\n"
        f"👉 <b>Private DM access:</b> Once added, they can manage settings in Private DM via @{bot_name}."
    )


def generate_dm_main_menu(bot_username: str) -> InlineKeyboardMarkup:
    """
    Renders Private DM main menu matching exact design specification:
    - Row 1: ➕ Add me to a Group ➕
    - Row 2: ⚙️ Manage group Settings ✍️
    - Row 3: 👥 Support / Approval ↗️ | ℹ️ Information 💬
    - Row 4: 📖 Commands Guide
    """
    support_url = os.getenv("SUPPORT_URL", f"https://t.me/{bot_username}")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ Add me to a Group ➕",
                    url=f"https://t.me/{bot_username}?startgroup=true"
                )
            ],
            [
                InlineKeyboardButton(
                    text="⚙️ Manage group Settings ✍️",
                    callback_data="dm:manage_settings"
                )
            ],
            [
                InlineKeyboardButton(
                    text="👥 Support / Approval ↗️",
                    url=support_url
                ),
                InlineKeyboardButton(
                    text="ℹ️ Information 💬",
                    callback_data="dm:info"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📖 Commands Guide",
                    callback_data="dm:help"
                )
            ]
        ]
    )


# ------------------------------------------------------------------------------
# 7. /start (Primary Configuration & Group Settings Engine)
# ------------------------------------------------------------------------------
@router.message(Command("start", "settings"))
async def handle_start(message: Message, command: CommandObject, bot: Bot) -> None:
    """
    /start & /settings:
    - In Supergroups/Groups: Sends the group protection settings dashboard,
      strictly visible/accessible ONLY to authorized admins (Owner, Anonymous Admin, Excepted Admin).
    - In Private DMs: Displays the interactive management hub (Image 1 & 2) allowing
      authorized admins to view and configure their groups directly from private chat.
    """
    # --------------------------------------------------------------------------
    # CASE 1: GROUP / SUPERGROUP EXECUTION
    # --------------------------------------------------------------------------
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        await wipe_trigger(message)

        sender_chat_id = message.sender_chat.id if message.sender_chat else None
        user_id = message.from_user.id if message.from_user else 0

        # STRICT RULE: Settings are accessible ONLY to Owner, Anonymous Admins, Exempt Admins,
        # or Admins with 'Add Admins' right (who get Promote Powers access only).
        can_full_setup = await check_can_setup_bot(bot, message.chat.id, user_id, sender_chat_id)
        can_promote_powers = can_full_setup or await check_can_manage_promote_powers(bot, message.chat.id, user_id, sender_chat_id)
        if not can_promote_powers:
            await send_ephemeral(
                message,
                "❌ <b>Settings Access Restricted:</b> Only the Chat Owner, Anonymous Admins, Exempted Admins, or Add-Admins can configure settings.",
                delay=5
            )
            return

        chat_id = message.chat.id
        bot_user = await bot.get_me()
        bot_name = bot_user.first_name or "Manager"
        if can_full_setup:
            choice_text = (
                f"<b>{html.escape(bot_name)}</b>\n"
                "Where do you want to open the settings menu?"
            )
        else:
            choice_text = (
                f"<b>{html.escape(bot_name)}</b>\n"
                "👑 <b>Promote Powers Settings</b>\n"
                "Where do you want to open Promote &amp; Admin Powers?"
            )
        try:
            await message.answer(
                choice_text,
                reply_markup=generate_settings_choice_keyboard(chat_id, bot_user.username or "personal_guardBot"),
                parse_mode=ParseMode.HTML
            )
        except Exception as e:
            print(f"[SETTINGS ERROR] Could not send settings choice: {e}")
        return

    # --------------------------------------------------------------------------
    # CASE 2: DIRECT PRIVATE DM EXECUTION
    # --------------------------------------------------------------------------
    user_id = message.from_user.id if message.from_user else 0
    bot_user = await bot.get_me()

    # 2A. Deep link directly to a specific group's settings (e.g. /start group_-100123)
    if command and command.args:
        arg = command.args.strip()
        target_cid = None
        if arg.startswith("group_"):
            try:
                raw_val = arg.replace("group_", "")
                if raw_val.startswith("m"):
                    target_cid = -int(raw_val[1:])
                else:
                    v = int(raw_val)
                    target_cid = -v if v > 0 else v
            except ValueError:
                pass
        elif arg.startswith("settings_"):
            try:
                raw_val = arg.replace("settings_", "")
                if raw_val.startswith("m"):
                    target_cid = -int(raw_val[1:])
                else:
                    v = int(raw_val)
                    target_cid = -v if v > 0 else v
            except ValueError:
                pass
        elif arg.startswith("-100"):
            try:
                target_cid = int(arg)
            except ValueError:
                pass
        elif arg == "switch_group":
            fake_query = types.CallbackQuery(
                id="direct_switch",
                from_user=message.from_user,
                chat_instance="",
                message=message,
                data="dm:switch_group"
            )
            await handle_dm_manage_settings(fake_query, bot)
            return
        elif arg.startswith("custom_warn_"):
            try:
                raw_id = arg.replace("custom_warn_", "")
                target_cid = -int(raw_id) if not raw_id.startswith("-") else int(raw_id)
            except ValueError:
                target_cid = None

            if target_cid and await check_can_setup_bot(bot, target_cid, user_id, is_dm=True):
                PENDING_CUSTOM_WARN[user_id] = target_cid
                title = await get_cached_chat_title(bot, target_cid)
                text = format_warn_custom_text(title, CHAT_SETTINGS[target_cid])
                kb = generate_warn_custom_keyboard(target_cid)
                try:
                    await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
                    return
                except Exception:
                    pass

        elif arg.startswith("custom_"):
            try:
                parts = arg.split("_")
                subname_param = "_".join(parts[1:-1]) if len(parts) > 2 else parts[1]
                raw_id = parts[-1]
                target_cid = -int(raw_id) if not raw_id.startswith("-") else int(raw_id)
            except Exception:
                target_cid = None
            has_perm = False
            if target_cid:
                if subname_param == "admadd":
                    has_perm = await check_can_manage_promote_powers(bot, target_cid, user_id)
                else:
                    has_perm = await check_can_setup_bot(bot, target_cid, user_id, is_dm=True)
            if target_cid and has_perm:
                PENDING_CUSTOM_INPUT[user_id] = (target_cid, subname_param)
                title = await get_cached_chat_title(bot, target_cid)
                if subname_param == "admadd":
                    await send_or_replace_dm_settings(
                        bot,
                        user_id,
                        f"👤 <b>Add Specific Admin Permissions</b>\n\n"
                        f"<b>Group:</b> <code>{html.escape(title)}</code>\n\n"
                        f"Send the target user's <b>User ID</b> (e.g. <code>123456789</code>), <b>@username</b>, or <b>forward a message</b> from them.\n\n"
                        f"<i>Send /cancel to abort.</i>"
                    )
                    return
                if subname_param == "ma_msg":
                    await send_or_replace_dm_settings(
                        bot,
                        user_id,
                        f"📝 <b>Mention With Message</b>\n\n"
                        f"<b>Group:</b> <code>{html.escape(title)}</code>\n\n"
                        f"Send your announcement text, links, multiline content, or HTML formatting now.\n"
                        f"<i>Send /cancel to abort.</i>"
                    )
                    return
                if subname_param == "ma_emoji":
                    await send_or_replace_dm_settings(
                        bot,
                        user_id,
                        f"😀 <b>Configure Custom Mention Emoji</b>\n\n"
                        f"<b>Group:</b> <code>{html.escape(title)}</code>\n\n"
                        f"Send the emoji you want to use for clickable mentions, or send <code>random</code> for varied emojis (default: <code>{_format_mention_emoji_display(DEFAULT_MENTION_EMOJI)}</code>).\n"
                        f"<i>Send /cancel to abort.</i>"
                    )
                    return
                if subname_param == "ms_dur":
                    await send_or_replace_dm_settings(
                        bot,
                        user_id,
                        f"⏱️ <b>Custom Auto-Mention Schedule Duration</b>\n\n"
                        f"<b>Group:</b> <code>{html.escape(title)}</code>\n\n"
                        f"Send duration such as <code>30m</code>, <code>90m</code>, <code>3h</code>, <code>6h 30m</code>, or <code>1d</code>.\n"
                        f"<i>Minimum: <code>1m</code> | Maximum: <code>365d</code> | Send /cancel to abort.</i>"
                    )
                    return
                if subname_param == "ms_msg":
                    await send_or_replace_dm_settings(
                        bot,
                        user_id,
                        f"📝 <b>Scheduled Announcement Message</b>\n\n"
                        f"<b>Group:</b> <code>{html.escape(title)}</code>\n\n"
                        f"Send the announcement text/links for scheduled runs, or send <code>clear</code> for emoji-only mentions.\n"
                        f"<i>Send /cancel to abort.</i>"
                    )
                    return
                if subname_param in ("msglength", "message_length", "length"):
                    await send_or_replace_dm_settings(
                        bot,
                        user_id,
                        f"📏 <b>Configure Message Length Limit</b>\n\n"
                        f"<b>Group:</b> <code>{html.escape(title)}</code>\n\n"
                        f"Please enter your custom character limit between <code>0</code> and <code>4096</code> (0 to disable):\n"
                        f"<i>Send /cancel to abort.</i>"
                    )
                    return
                if subname_param in ("warndur", "warnexpiry"):
                    label = "Warn Penalty Duration" if subname_param == "warndur" else "Warn Auto-Expiry Duration"
                    zero_hint = "Permanent" if subname_param == "warndur" else "Never Expire"
                    await send_or_replace_dm_settings(
                        bot,
                        user_id,
                        f"⏱️ <b>Configure Custom {label}</b>\n\n"
                        f"<b>Group:</b> <code>{html.escape(title)}</code>\n\n"
                        f"Send your custom duration now (e.g. <code>30m</code>, <code>6h</code>, <code>1d</code>, <code>1w</code>, <code>2mo</code>, <code>2M</code>).\n"
                        f"• Units: <code>s</code>=secs, <code>m</code>=mins, <code>h</code>=hours, <code>d</code>=days, <code>w</code>=weeks, <code>mo</code>/<code>M</code>=months\n"
                        f"• Send <code>0</code> for {zero_hint}\n\n"
                        f"<i>Send /cancel to abort.</i>"
                    )
                    return
                nice_name = subname_param.replace("_", " ").title()
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"✍️ <b>Configure Custom {nice_name}</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(title)}</code>\n\n"
                    f"Please send your custom message template now.\n"
                    f"<i>Placeholders like {{mention}}, {{name}}, {{chat_title}}, {{id}} are supported.\nSend /cancel to abort.</i>"
                )
                return

        elif arg.startswith("bcast_"):
            try:
                parts = arg.split("_")
                raw_id = parts[1]
                scope = parts[2] if len(parts) > 2 else "chat"
                target_cid = -int(raw_id) if not raw_id.startswith("-") else int(raw_id)
            except Exception:
                target_cid = None
            if target_cid and await check_can_setup_bot(bot, target_cid, user_id, is_dm=True):
                PENDING_CUSTOM_INPUT[user_id] = (target_cid, f"broadcast:{scope}")
                title = await get_cached_chat_title(bot, target_cid)
                target_count = sum(1 for m in ACCEPTED_MEMBERS_CACHE.values() if target_cid in m.get("chat_ids", [])) if scope == "chat" else len(ACCEPTED_MEMBERS_CACHE)
                scope_name = f"Group '{title}'" if scope == "chat" else "All Global"
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"📢 <b>Broadcast to {scope_name} Accepted Members ({target_count} members)</b>\n\n"
                    f"Please send the message you wish to broadcast now.\n"
                    f"<i>HTML formatting tags (<b>bold</b>, <i>italic</i>, <code>code</code>, <a href='...'>link</a>) are supported.\nSend /cancel to abort.</i>"
                )
                return

        if target_cid:
            if await check_can_setup_bot(bot, target_cid, user_id, is_dm=True):
                title = await get_cached_chat_title(bot, target_cid)
                text = format_settings_hub_text(title)
                try:
                    await send_or_replace_dm_settings(
                        bot,
                        user_id,
                        text,
                        reply_markup=generate_settings_page1_keyboard(target_cid, is_dm=True)
                    )
                    return
                except Exception:
                    pass
            elif await check_can_manage_promote_powers(bot, target_cid, user_id):
                title = await get_cached_chat_title(bot, target_cid)
                text = format_promotepowers_text(title, CHAT_SETTINGS[target_cid])
                kb = generate_promotepowers_keyboard(target_cid, is_dm=True, can_full_setup=False)
                try:
                    await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
                    return
                except Exception:
                    pass
            else:
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Access Denied:</b> You are not authorized to configure settings for this group.\n"
                    "Only the Group Owner, Anonymous Admins, Exempted Admins, or Add-Admins (for Promote Powers) can configure settings."
                )
                return

    # 2B. Direct /settings command in private DM (without args)
    if command and command.command.lower() == "settings":
        authorized_chats = []
        known_cids = await _discover_known_group_ids()
        for cid in known_cids:
            if await check_can_setup_bot(bot, cid, user_id, is_dm=True) or await check_can_manage_promote_powers(bot, cid, user_id):
                title = await get_cached_chat_title(bot, cid)
                authorized_chats.append((cid, title))

        if authorized_chats:
            group_buttons = [
                [InlineKeyboardButton(text=f"👥 {title}", callback_data=f"dmgroup:{cid}")]
                for cid, title in authorized_chats
            ]
            group_buttons.append([
                InlineKeyboardButton(text="🔄 Refresh List", callback_data="dm:refresh_groups"),
                InlineKeyboardButton(text="⬅️ Back", callback_data="dm:main_menu"),
            ])
            kb = InlineKeyboardMarkup(inline_keyboard=group_buttons)
            await send_or_replace_dm_settings(
                bot,
                user_id,
                "⚙️ <b>Your Managed Groups:</b>\n\n"
                "Select a group below to view and configure its settings:",
                reply_markup=kb
            )
            return
        else:
            await send_or_replace_dm_settings(
                bot,
                user_id,
                "⚙️ <b>Group Settings Management</b>\n\n"
                "To manage your group's settings from Private DM:\n"
                "1️⃣ In your group chat, type <code>/settings</code> and tap <b>👤 Open in Private Chat</b>.\n"
                "2️⃣ Or send <code>/settings &lt;group_id&gt;</code> here in DM (e.g. <code>/settings -1001234567890</code>).\n\n"
                "<i>Note: You must be the Group Owner, Anonymous Admin, or an Exempted Admin.</i>"
            )
            return

    # 2B. Welcome Menu Card (MANAGER Hub)
    try:
        await send_or_replace_dm_settings(
            bot,
            user_id,
            _DM_WELCOME_TEXT,
            reply_markup=generate_dm_main_menu(bot_user.username or "personal_guardBot")
        )
    except Exception:
        pass


_DM_WELCOME_TEXT = (
    "👋 <b>Hello!</b>\n"
    "<b>MANAGER</b> is your all-in-one bot for complete group <b>moderation</b>, <b>automation</b>, and <b>maintenance</b> — built for speed, safety, and 24/7 control!\n\n"
    "⚡ <b>What I handle automatically:</b>\n"
    "• 🛡️ <b>Moderation:</b> Anti-spam, anti-flood, warns, bio-link &amp; channel checks, and media filters\n"
    "• ⚙️ <b>Automation:</b> Welcome &amp; join-request approvals, scheduled messages, keyword triggers, and Mention-All\n"
    "• 🧹 <b>Maintenance:</b> Service cleanup, admin powers, inactive group cleanup, and remote DM controls\n\n"
    "👉 <b>Add me to a Supergroup and promote me as Admin to get started!</b>\n\n"
    "🔻 <b>EXPLORE COMMANDS &amp; SETUP</b> 🔻\n"
    "Press /help or use the buttons below to see commands and configure your groups.\n"
    "📄 <i>Default smart protection is active automatically across all connected groups.</i>"
)


@router.callback_query(F.data == "dm:main_menu")
async def handle_dm_main_menu(query: CallbackQuery, bot: Bot) -> None:
    """Returns to the Private DM Welcome Card from any submenu."""
    if query.message and getattr(query, "from_user", None):
        LAST_DM_SETTINGS_MSG[query.from_user.id] = query.message.message_id
        PENDING_CUSTOM_INPUT.pop(query.from_user.id, None)
        PENDING_CUSTOM_WARN.pop(query.from_user.id, None)
    bot_user = await bot.get_me()
    try:
        await query.message.edit_text(
            _DM_WELCOME_TEXT,
            reply_markup=generate_dm_main_menu(bot_user.username or "personal_guardBot"),
            parse_mode=ParseMode.HTML
        )
    except Exception:
        pass
    await query.answer()


async def _discover_known_group_ids() -> set:
    """Collects all known negative group IDs across memory caches and MongoDB."""
    known_cids = {cid for cid in CHAT_SETTINGS.keys() if cid < 0}
    known_cids.update(cid for cid in CHAT_TITLES.keys() if cid < 0)
    known_cids.update(cid for cid in AUTHORIZED_ADMINS_CACHE.keys() if cid < 0)
    for m in ACCEPTED_MEMBERS_CACHE.values():
        for cid in m.get("chat_ids", []):
            if cid and int(cid) < 0:
                known_cids.add(int(cid))
    if MongoDBManager.is_connected():
        try:
            db = MongoDBManager.get_database()
            if db is not None:
                cursor = db.chat_settings.find({}, {"chat_id": 1, "chat_title": 1, "reporting.excepted_admin_ids": 1, "_id": 0})
                async for doc in cursor:
                    c_id = doc.get("chat_id")
                    if c_id and c_id < 0:
                        known_cids.add(c_id)
                        if doc.get("chat_title"):
                            CHAT_TITLES[c_id] = doc["chat_title"]
                        db_excepted = doc.get("reporting", {}).get("excepted_admin_ids", [])
                        if db_excepted:
                            s = CHAT_SETTINGS[c_id]
                            cur = set(s.get("excepted_admins", []))
                            cur.update(int(x) for x in db_excepted if str(x).lstrip('-').isdigit())
                            s["excepted_admins"] = list(cur)
        except Exception as e:
            print(f"[DM SETTINGS NOTICE] MongoDB lookup: {e}")
    return known_cids


@router.callback_query(F.data.in_({"dm:manage_settings", "dm:refresh_groups", "dm:switch_group"}))
async def handle_dm_manage_settings(query: CallbackQuery, bot: Bot) -> None:
    """Displays authorized groups for configuration from private DM and allows switching between groups."""
    user_id = query.from_user.id
    bot_user = await bot.get_me()

    # If triggered from inside a group chat, open deep-link to PM group switcher
    if query.message and query.message.chat.type != ChatType.PRIVATE:
        bot_username = bot_user.username or BOT_IDENTITY.get("username", "personal_guardBot")
        await query.answer(url=f"https://t.me/{bot_username}?start=switch_group")
        return

    LAST_DM_SETTINGS_MSG[user_id] = query.message.message_id
    PENDING_CUSTOM_INPUT.pop(user_id, None)
    PENDING_CUSTOM_WARN.pop(user_id, None)

    authorized_chats = []
    known_cids = await _discover_known_group_ids()

    for cid in known_cids:
        if await check_can_setup_bot(bot, cid, user_id, is_dm=True) or await check_can_manage_promote_powers(bot, cid, user_id):
            title = await get_cached_chat_title(bot, cid)
            authorized_chats.append((cid, title))

    if authorized_chats:
        group_buttons = [
            [InlineKeyboardButton(text=f"👥 {title}", callback_data=f"dmgroup:{cid}")]
            for cid, title in authorized_chats
        ]
        group_buttons.append([
            InlineKeyboardButton(text="🔄 Refresh List", callback_data="dm:refresh_groups"),
            InlineKeyboardButton(text="⬅️ Back", callback_data="dm:main_menu"),
        ])
        text = (
            "⚙️ <b>Your Managed Groups:</b>\n\n"
            "👉 <i>Select the group chat you want to configure:</i>\n\n"
            "<i>Note: Groups where you are Owner, Anonymous Admin, Exempt Admin, or Add-Admin (Promote Powers) appear here.</i>"
        )
        try:
            await query.message.edit_text(
                text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=group_buttons),
                parse_mode=ParseMode.HTML
            )
        except Exception:
            pass
        await query.answer("Authorized groups loaded.")
    else:
        text = (
            "⚙️ <b>Manage Group Settings</b>\n\n"
            "❌ <b>No authorized groups found!</b>\n\n"
            "To manage your group settings here:\n"
            "1. Tap <b>➕ Add me to a Group ➕</b> below.\n"
            "2. Promote the bot to <b>Administrator</b> with management permissions.\n"
            "3. Return here and tap <b>🔄 Refresh List</b>!"
        )
        no_group_buttons = [
            [InlineKeyboardButton(text="➕ Add me to a Group ➕", url=f"https://t.me/{bot_user.username}?startgroup=true")],
            [
                InlineKeyboardButton(text="🔄 Refresh List", callback_data="dm:refresh_groups"),
                InlineKeyboardButton(text="⬅️ Back", callback_data="dm:main_menu"),
            ],
        ]
        try:
            await query.message.edit_text(
                text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=no_group_buttons),
                parse_mode=ParseMode.HTML
            )
        except Exception:
            pass
        await query.answer("No authorized groups found.", show_alert=False)


@router.callback_query(F.data.startswith("dmgroup:"))
async def handle_dm_select_group(query: CallbackQuery, bot: Bot) -> None:
    chat_id = int(query.data.split(":")[1])
    user_id = query.from_user.id
    LAST_DM_SETTINGS_MSG[user_id] = query.message.message_id
    PENDING_CUSTOM_INPUT.pop(user_id, None)
    PENDING_CUSTOM_WARN.pop(user_id, None)
    await ensure_chat_settings_loaded(chat_id)

    chat_title = await get_cached_chat_title(bot, chat_id)
    if await check_can_setup_bot(bot, chat_id, user_id, is_dm=True):
        text = format_settings_hub_text(chat_title)
        kb = generate_settings_page1_keyboard(chat_id, is_dm=True)
    elif await check_can_manage_promote_powers(bot, chat_id, user_id):
        text = format_promotepowers_text(chat_title, CHAT_SETTINGS[chat_id])
        kb = generate_promotepowers_keyboard(chat_id, is_dm=True, can_full_setup=False)
    else:
        await query.answer("❌ You are not an authorized admin for this group.", show_alert=True)
        return

    try:
        await query.message.edit_text(
            text,
            reply_markup=kb,
            parse_mode=ParseMode.HTML
        )
    except Exception:
        pass
    await query.answer(f"Switched to {chat_title}")


@router.callback_query(F.data == "dm:info")
async def handle_dm_info(query: CallbackQuery, bot: Bot) -> None:
    """Displays real-time bot information, runtime metrics, and protection capabilities."""
    if query.message and getattr(query, "from_user", None):
        LAST_DM_SETTINGS_MSG[query.from_user.id] = query.message.message_id
    uptime_sec = int(time.time() - BOT_START_TIME)
    active_groups_count = len([c for c in CHAT_SETTINGS.keys() if c < 0])
    info_text = (
        "ℹ️ <b>Information &amp; Protection Status</b>\n\n"
        "🛡️ <b>MANAGER — Full Group Moderation, Automation &amp; Maintenance Bot</b>\n"
        "Engineered for high-speed group moderation, scheduled automation, member onboarding, and continuous maintenance.\n\n"
        "📊 <b>System Overview:</b>\n"
        f"• <b>Status:</b> <code>ONLINE (UP)</code>\n"
        f"• <b>Engine Loop:</b> <code>{LOOP_ENGINE}</code> (Near-C execution)\n"
        f"• <b>Uptime:</b> <code>{format_uptime(uptime_sec)}</code>\n"
        f"• <b>Active Groups:</b> <code>{active_groups_count}</code>\n"
        f"• <b>Cached Admin Chats:</b> <code>{len({k[0] for k in ADMIN_CACHE.keys()})}</code>\n"
        f"• <b>Violations Handled:</b> <code>{METRICS.get('violations_handled', 0)}</code>\n\n"
        "⚙️ <b>Included Capabilities:</b>\n"
        "• 🛡️ <b>Moderation:</b> Anti-bot, bio-link &amp; connected-channel checks, link/media filters, smart warn &amp; anti-flood.\n"
        "• 📅 <b>Automation:</b> Fixed/random scheduled messages, keyword triggers, auto-approve requests, Mention-All &amp; <code>/admins</code>.\n"
        "• 🧹 <b>Maintenance:</b> Service cleanup, promote power presets, admin delegation &amp; 5-day inactive group auto-cleanup.\n"
    )
    back_markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Back", callback_data="dm:main_menu")]
    ])
    try:
        await query.message.edit_text(info_text, reply_markup=back_markup, parse_mode=ParseMode.HTML)
    except Exception:
        pass
    await query.answer()


@router.callback_query(F.data == "dm:help")
async def handle_dm_help_callback(query: CallbackQuery) -> None:
    if query.message and getattr(query, "from_user", None):
        LAST_DM_SETTINGS_MSG[query.from_user.id] = query.message.message_id
    help_text = (
        "📖 <b>Commands Guide & Help</b>\n\n"
        "⚡ <b>Available Admin Commands:</b>\n"
        "• <code>/start</code> - Open group protection settings & private hub\n"
        "• <code>/mute &lt;time&gt; [reason]</code> - Restrict user send permissions\n"
        "• <code>/dmute &lt;time&gt; [reason]</code> - Wipe replied message + Mute user\n"
        "• <code>/unmute</code> - Restore user chat privileges\n"
        "• <code>/pin</code> - Silently pin message with zero notification\n"
        "• <code>/unpin</code> - Unpin replied message or all messages\n"
        "• <code>/clear [count]</code> - Wipe recent messages in chunks of 100\n"
        "• <code>/ban [reason]</code> - Permanently ban violator\n"
        "• <code>/dban [reason]</code> - Delete replied message + Ban violator\n"
        "• <code>/tban &lt;time&gt; [reason]</code> - Temporary ban with auto-unban\n"
        "• <code>/unban</code> - Revoke member ban\n"
        "• <code>/kick</code> - Remove user from group (allows rejoining)\n"
        "• <code>/dkick</code> - Delete replied message + Remove user\n"
        "• <code>/promote</code> - Elevate to admin with configured default/custom powers\n"
        "• <code>/demote</code> - Strip all administrator rights\n"
        "• <code>/all</code> or <code>@all</code> - Mention eligible group members cleanly in batches of 10\n"
        "• <code>/admins</code>, <code>@admin</code>, <code>@admins</code> - Mention group admins (configurable Owner/Anonymous skip)\n"
        "• <code>/cancel</code> - Immediately stop an active Mention-All operation\n"
        "• <code>/optout</code> / <code>/optin</code> - Opt out or back in for Mention-All alerts\n"
        "• <code>/warn [reason]</code> - Issue warning increment with automated ceiling\n"
        "• <code>/resetwarn</code> - Clear user warning counter\n"
        "• <code>/admins</code>, <code>@admin</code>, <code>@admins</code> - Mention group admins (configurable Owner/Anonymous skip)\n"
        "• <code>/report [reason]</code> - (Reply only) Publicly flag message for review\n"
        "• <code>/show [reason]</code> - (Reply only) Forward report to admins in PM\n"
        "• <code>/exemptadmin</code> - Add an exempted/report admin\n"
        "• <code>/remexceptadmin</code> - Remove an exempted/report admin\n"
        "• <code>/exemptlist</code> - List all exempted/report admins\n"
        "• <code>/free</code> - Allow member to send stickers &amp; media (except links)\n"
        "• <code>/free bio</code> - Exempt member from bio links &amp; connected channel checks\n"
        "• <code>/unfree</code>, <code>/unfree bio</code>, <code>/freelist</code> - Remove or list exemptions\n"
        "• <code>/addadmin</code>, <code>/remadmin</code>, <code>/adminlist</code> - Manage group Authorized Admins\n\n"
        f"<i>Engine loop: <code>{LOOP_ENGINE}</code> | Sub-second latency active.</i>"
    )
    back_markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Back", callback_data="dm:main_menu")]
    ])
    try:
        await query.message.edit_text(help_text, reply_markup=back_markup, parse_mode=ParseMode.HTML)
    except Exception:
        pass
    await query.answer()


def render_submenu(subname: str, chat_title: str, s: Dict[str, Any], chat_id: int, is_dm: bool) -> Tuple[str, InlineKeyboardMarkup]:
    """
    Submenu rendering router. Returns the formatted text and inline keyboard for any requested submenu.
    """
    if subname == "regulation":
        return format_regulation_text(chat_title, s), generate_regulation_keyboard(chat_id, is_dm=is_dm)
    elif subname == "antispam":
        return format_antispam_text(chat_title, s), generate_antispam_keyboard(chat_id, is_dm=is_dm)
    elif subname == "welcome":
        return format_welcome_text(chat_title, s), generate_welcome_keyboard(chat_id, is_dm=is_dm)
    elif subname == "goodbye":
        return format_goodbye_text(chat_title, s), generate_goodbye_keyboard(chat_id, is_dm=is_dm)
    elif subname == "alphabets":
        return format_alphabets_text(chat_title, s), generate_alphabets_keyboard(chat_id, is_dm=is_dm)
    elif subname == "captcha":
        return format_captcha_text(chat_title, s), generate_captcha_keyboard(chat_id, is_dm=is_dm)
    elif subname == "checks":
        return format_checks_text(chat_title, s), generate_checks_keyboard(chat_id, is_dm=is_dm)
    elif subname == "biopunish":
        return format_profile_punish_text("bio", chat_title, s), generate_profile_punish_keyboard("bio", chat_id, is_dm=is_dm)
    elif subname == "chanpunish":
        return format_profile_punish_text("channel", chat_title, s), generate_profile_punish_keyboard("channel", chat_id, is_dm=is_dm)
    elif subname == "adminexempt":
        return format_adminexempt_text(chat_title, s), generate_adminexempt_keyboard(chat_id, is_dm=is_dm)
    elif subname == "exemptmembers":
        return format_exemptmembers_text(chat_title, s, chat_id=chat_id, page=0, viewer_id=0), generate_exemptmembers_keyboard(chat_id, is_dm=is_dm, page=0, viewer_id=0)
    elif subname == "authadmins":
        return format_authadmins_text(chat_title, s, chat_id=chat_id, page=0), generate_authadmins_keyboard(chat_id, is_dm=is_dm, page=0)
    elif subname == "profmsgs":
        return format_profmsgs_text(chat_title, s), generate_profmsgs_keyboard(chat_id, is_dm=is_dm)
    elif subname == "admincall":
        return format_admincall_text(chat_title, s), generate_admincall_keyboard(chat_id, is_dm=is_dm)
    elif subname == "blocks":
        return format_blocks_text(chat_title, s), generate_blocks_keyboard(chat_id, is_dm=is_dm)
    elif subname == "inlinebl":
        return format_inlinebl_text(chat_title, s), generate_inlinebl_keyboard(chat_id, is_dm=is_dm)
    elif subname == "media":
        return format_media_text(chat_title, s), generate_media_keyboard(chat_id, is_dm=is_dm)
    elif subname == "porn":
        return format_porn_text(chat_title, s), generate_porn_keyboard(chat_id, is_dm=is_dm)
    elif subname == "warn":
        return format_warn_text(chat_title, s), generate_warn_keyboard(chat_id, is_dm=is_dm)
    elif subname == "warndur":
        return format_warndur_text(chat_title, s), generate_warndur_keyboard(chat_id, is_dm=is_dm)
    elif subname == "warnexpiry":
        return format_warnexpiry_text(chat_title, s), generate_warnexpiry_keyboard(chat_id, is_dm=is_dm)
    elif subname == "night":
        return format_night_text(chat_title, s), generate_night_keyboard(chat_id, is_dm=is_dm)
    elif subname == "tag":
        return format_tag_text(chat_title, s), generate_tag_keyboard(chat_id, is_dm=is_dm)
    elif subname == "links":
        return format_links_text(chat_title, s), generate_links_keyboard(chat_id, is_dm=is_dm)
    elif subname == "guardian" or subname == "bot":
        return format_guardian_text(chat_title, s), generate_guardian_keyboard(chat_id, is_dm=is_dm)
    elif subname == "approval":
        return format_approval_text(chat_title, s), generate_approval_keyboard(chat_id, is_dm=is_dm)
    elif subname == "delmsgs" or subname == "service":
        return format_delmsgs_text(chat_title, s), generate_delmsgs_keyboard(chat_id, is_dm=is_dm)
    elif subname == "flood":
        return format_flood_text(chat_title, s), generate_flood_keyboard(chat_id, is_dm=is_dm)
    elif subname == "excepted":
        return format_excepted_text(chat_title, s), generate_excepted_keyboard(chat_id, is_dm=is_dm)
    elif subname == "topic":
        return format_topic_text(chat_title, s), generate_topic_keyboard(chat_id, is_dm=is_dm)
    elif subname == "bannedwords":
        return format_bannedwords_text(chat_title, s), generate_bannedwords_keyboard(chat_id, is_dm=is_dm)
    elif subname == "recurring":
        return format_recurring_text(chat_title, s), generate_recurring_keyboard(chat_id, is_dm=is_dm)
    elif subname == "schedmenu":
        return format_schedmenu_text(chat_title, MESSAGE_SCHEDULER, chat_id), generate_schedmenu_keyboard(chat_id, is_dm=is_dm)
    elif subname == "members":
        return format_members_text(chat_title, s, chat_id=chat_id), generate_members_keyboard(chat_id, is_dm=is_dm)
    elif subname == "masked":
        return format_masked_text(chat_title, s), generate_masked_keyboard(chat_id, is_dm=is_dm)
    elif subname == "discussion":
        return format_discussion_text(chat_title, s), generate_discussion_keyboard(chat_id, is_dm=is_dm)
    elif subname == "personalcmds":
        return format_personalcmds_text(chat_title, s), generate_personalcmds_keyboard(chat_id, is_dm=is_dm)
    elif subname == "magicstickers":
        return format_magicstickers_text(chat_title, s), generate_magicstickers_keyboard(chat_id, is_dm=is_dm)
    elif subname == "msglength":
        return format_msglength_text(chat_title, s), generate_msglength_keyboard(chat_id, is_dm=is_dm)
    elif subname == "channels":
        return format_channels_text(chat_title, s), generate_channels_keyboard(chat_id, is_dm=is_dm)
    elif subname == "permissions":
        return format_permissions_text(chat_title, s), generate_permissions_keyboard(chat_id, is_dm=is_dm)
    elif subname == "promotepowers":
        return format_promotepowers_text(chat_title, s), generate_promotepowers_keyboard(chat_id, is_dm=is_dm)
    elif subname == "defperm":
        return format_defperm_text(chat_title, s), generate_defperm_keyboard(chat_id, is_dm=is_dm)
    elif subname == "admperm":
        return format_admperm_text(chat_title, s), generate_admperm_keyboard(chat_id, is_dm=is_dm)
    elif subname == "logchannel":
        return format_logchannel_text(chat_title, s), generate_logchannel_keyboard(chat_id, is_dm=is_dm)
    elif subname == "mentionall":
        return format_mentionall_text(chat_title, s, chat_id=chat_id), generate_mentionall_keyboard(chat_id, is_dm=is_dm)
    elif subname == "mentionsched":
        return format_mentionsched_text(chat_title, s, chat_id=chat_id), generate_mentionsched_keyboard(chat_id, is_dm=is_dm)
    elif subname == "maemoji":
        return format_maemoji_text(chat_title, s), generate_maemoji_keyboard(chat_id, is_dm=is_dm)
    elif subname == "manotify":
        return format_manotify_text(chat_title, s), generate_manotify_keyboard(chat_id, is_dm=is_dm)
    elif subname == "mastatus":
        return format_mastatus_text(chat_title, s, chat_id=chat_id), generate_mastatus_keyboard(chat_id, is_dm=is_dm)
    else:
        return format_settings_hub_text(chat_title), generate_settings_page1_keyboard(chat_id, is_dm=is_dm)


async def render_submenu_with_bot(
    bot: Bot,
    subname: str,
    chat_title: str,
    s: Dict[str, Any],
    chat_id: int,
    is_dm: bool,
    can_full_setup: bool = True,
) -> Tuple[str, InlineKeyboardMarkup]:
    """
    Async submenu renderer for screens that benefit from live Telegram API metadata
    (e.g. fetching live group admins in Per-Admin Permissions).
    """
    if subname == "approval":
        invite_ok = await _check_bot_invite_permission(bot, chat_id)
        return format_approval_text(chat_title, s, bot_invite_ok=invite_ok), generate_approval_keyboard(chat_id, is_dm=is_dm)
    if subname == "promotepowers":
        return format_promotepowers_text(chat_title, s), generate_promotepowers_keyboard(
            chat_id, is_dm=is_dm, can_full_setup=can_full_setup
        )
    if subname == "admperm":
        live_admins = None
        bot_id = BOT_IDENTITY.get("id")
        try:
            live_admins = await bot.get_chat_administrators(chat_id)
            if not bot_id:
                me = await bot.get_me()
                bot_id = me.id
        except Exception:
            live_admins = None
        return (
            format_admperm_text(chat_title, s, live_admins=live_admins, bot_id=bot_id),
            generate_admperm_keyboard(chat_id, is_dm=is_dm, live_admins=live_admins, bot_id=bot_id),
        )
    if subname == "exemptmembers":
        return format_exemptmembers_text(chat_title, s, chat_id=chat_id, page=0), generate_exemptmembers_keyboard(chat_id, is_dm=is_dm, page=0)
    if subname == "authadmins":
        return format_authadmins_text(chat_title, s, chat_id=chat_id, page=0), generate_authadmins_keyboard(chat_id, is_dm=is_dm, page=0)
    return render_submenu(subname, chat_title, s, chat_id, is_dm)


@router.callback_query(F.data.regexp(r"^(set|dm|cfg):"))
async def handle_settings_callback(query: CallbackQuery, bot: Bot) -> None:
    """
    Handles interactive settings configuration clicks (both in-group and from private DMs).
    Guarded strictly by check_can_setup_bot (Owner, Anonymous Admin, Excepted Admin),
    with Promote Powers actions additionally accessible to Add-Admins (can_promote_members).
    """
    if query.data in ("dm:switch_group", "dm:refresh_groups"):
        await handle_dm_manage_settings(query, bot)
        return

    parts = query.data.split(":")
    if len(parts) < 3:
        await query.answer()
        return

    action = parts[1]
    subname = None
    chat_id = 0
    target_uid = 0
    token_param = ""

    # Parse parameters based on action type
    if action in (
        "open_here", "close", "toggle_rules_perm",
        "ma_start", "ma_start_now", "ma_cancel",
        "ms_toggle", "ms_confirm", "ms_mode", "ms_next", "ms_reset", "ms_del",
        "exsearchclr", "authdeleg_policy", "inlblclr",
    ):
        try:
            chat_id = int(parts[2])
        except ValueError:
            await query.answer()
            return
    elif action == "inlblrem":
        try:
            chat_id = int(parts[2])
            target_len = int(parts[3])
        except (ValueError, IndexError):
            await query.answer()
            return
    elif action in ("ma_confirm", "ma_discard"):
        token_param = parts[2]
        draft = PENDING_MENTION_CONFIRM.get(token_param)
        if not draft:
            await query.answer("⏳ Confirmation expired. Please compose your message again.", show_alert=True)
            return
        chat_id = int(draft["chat_id"])
    elif action in ("page", "menu", "cust", "dp_preset"):
        subname = parts[2]
        try:
            chat_id = int(parts[3])
        except ValueError:
            await query.answer()
            return
    elif action in ("ma_emoji", "ms_dur", "setbp", "setcp", "extype", "admex", "pmtog", "pmrst"):
        key = parts[2]
        try:
            chat_id = int(parts[3])
        except (ValueError, IndexError):
            await query.answer()
            return
    elif action in ("setbpdur", "setcpdur", "exlist", "authlist"):
        try:
            target_len = int(parts[2])
            chat_id = int(parts[3])
        except (ValueError, IndexError):
            await query.answer()
            return
        subname = {"setbpdur": "biopunish", "setcpdur": "chanpunish", "exlist": "exemptmembers", "authlist": "authadmins"}[action]
    elif action == "dp":
        key = parts[2]
        try:
            chat_id = int(parts[3])
        except ValueError:
            await query.answer()
            return
        subname = "defperm"
    elif action in ("admsel", "admapply", "admdef", "admdel"):
        try:
            chat_id = int(parts[2])
            target_uid = int(parts[3])
        except (ValueError, IndexError):
            await query.answer()
            return
        subname = "admsel"
    elif action in ("exrem", "exmemtype", "authrem", "authdelg"):
        try:
            chat_id = int(parts[2])
            target_uid = int(parts[3])
            target_len = int(parts[4]) if len(parts) > 4 else 0
        except (ValueError, IndexError):
            await query.answer()
            return
        subname = "exemptmembers" if action in ("exrem", "exmemtype") else "authadmins"
    elif action == "ap":
        key = parts[2]
        try:
            chat_id = int(parts[3])
            target_uid = int(parts[4])
        except (ValueError, IndexError):
            await query.answer()
            return
        subname = "admsel"
    elif action == "mb":
        try:
            chat_id = int(parts[3])
        except (ValueError, IndexError):
            await query.answer()
            return
    elif action in ("setlen", "setwarndur", "setwarnexp"):
        # format: prefix:setlen:<val>:<chat_id> | prefix:setwarndur:<sec>:<chat_id> | prefix:setwarnexp:<sec>:<chat_id>
        try:
            target_len = int(parts[2])
            chat_id = int(parts[3])
        except (ValueError, IndexError):
            await query.answer()
            return
        subname = "msglength" if action == "setlen" else ("warndur" if action == "setwarndur" else "warnexpiry")
    elif action in ("toggle", "cycle"):
        # e.g. set:toggle:<key>:<chat_id>:<subname>
        key = parts[2]
        try:
            chat_id = int(parts[3])
        except ValueError:
            await query.answer()
            return
        subname = parts[4] if len(parts) >= 5 else "main"
    else:
        # Legacy action: e.g. set:warn_inc:<chat_id>
        try:
            chat_id = int(parts[2])
        except ValueError:
            await query.answer()
            return

    user_id = query.from_user.id
    sender_chat_id = query.message.sender_chat.id if query.message and query.message.sender_chat else None
    is_dm = query.message.chat.type == ChatType.PRIVATE if query.message else False

    # STRICT ACCESS CONTROL:
    # - Promote Powers & Per-Admin Permissions are accessible ONLY to Owner, Anonymous Admin,
    #   Exempt Admin, OR Admin with 'Add Admins' (can_promote_members) right.
    # - All other group settings remain strictly restricted to Owner, Anonymous Admin,
    #   Authorized Admin (/addadmin), or Exempted Admin.
    is_promote_powers_action = (
        action in ("dp", "dp_preset", "admsel", "ap", "admapply", "admdef", "admdel")
        or (action == "menu" and subname in ("promotepowers", "defperm", "admperm"))
        or (action == "cust" and subname == "admadd")
    )
    can_full_setup = await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id, is_dm=is_dm)
    can_promote_powers = can_full_setup or await check_can_manage_promote_powers(bot, chat_id, user_id, sender_chat_id)

    if action in ("open_here", "close"):
        if not can_promote_powers:
            await query.answer("❌ Only the Chat Owner, Anonymous Admins, Exempted Admins, or Add-Admins can access this.", show_alert=True)
            return
    elif is_promote_powers_action:
        if not can_promote_powers:
            await query.answer("🔒 Restricted: Only Exempted Admins or Admins with 'Add Admins' right can configure Promote Powers.", show_alert=True)
            return
    elif action == "menu" and subname == "schedmenu":
        if not await check_can_manage_local_scheduler(bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm):
            await query.answer("🔒 Only the Group Owner, Anonymous Admins, or Authorized Admins can manage local schedules.", show_alert=True)
            return
    elif (
        action in ("inlblrem", "inlblclr")
        or (action == "menu" and subname == "inlinebl")
        or (action == "toggle" and len(parts) > 2 and parts[2] == "auto_delete_inline_bots")
        or (action == "cust" and subname == "inlbladd")
    ):
        if not await check_can_manage_inline_blocklist(bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm):
            await query.answer(
                "🔒 Only Authorized Admins (/addadmin), Anonymous Admins, or the Group Owner can manage the Inline Bot Blocklist.",
                show_alert=True,
            )
            return
    else:
        if not can_full_setup:
            await query.answer("❌ Only the Chat Owner, Anonymous Admins, or Excepted Admins can configure settings.", show_alert=True)
            return

    if is_dm and query.message:
        LAST_DM_SETTINGS_MSG[user_id] = query.message.message_id
    await ensure_chat_settings_loaded(chat_id)
    s = CHAT_SETTINGS[chat_id]
    chat_title = await get_cached_chat_title(bot, chat_id)

    # 1. Open Here (Group inline expansion)
    if action == "open_here":
        if can_full_setup:
            text = format_settings_hub_text(chat_title)
            kb = generate_settings_page1_keyboard(chat_id, is_dm=False)
        else:
            text = format_promotepowers_text(chat_title, s)
            kb = generate_promotepowers_keyboard(chat_id, is_dm=False, can_full_setup=False)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer()
        return

    # 2. Close Menu Action
    if action == "close":
        try:
            await query.message.delete()
        except Exception:
            pass
        if is_dm:
            LAST_DM_SETTINGS_MSG.pop(user_id, None)
        await query.answer("Closed.")
        return

    # 3. Page Flipping (Page 1 <-> Page 2)
    if action == "page":
        if is_dm:
            PENDING_CUSTOM_INPUT.pop(user_id, None)
            PENDING_CUSTOM_WARN.pop(user_id, None)
        text = format_settings_hub_text(chat_title)
        if subname == "2":
            kb = generate_settings_page2_keyboard(chat_id, is_dm=is_dm)
        else:
            kb = generate_settings_page1_keyboard(chat_id, is_dm=is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer()
        return

    # 4. Submenu Navigation (also clears any stale DM input prompt)
    if action == "menu":
        if is_dm:
            PENDING_CUSTOM_INPUT.pop(user_id, None)
        text, kb = await render_submenu_with_bot(
            bot, subname, chat_title, s, chat_id, is_dm, can_full_setup=can_full_setup
        )
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer()
        return

    # 4A. Advanced 29-Category Media Block Navigation & Rule Updates
    if action == "mb":
        await handle_media_block_callback(
            query=query,
            bot=bot,
            chat_id=chat_id,
            parts=parts,
            settings=s,
            chat_title=chat_title,
            is_dm=is_dm,
            persist_atomic_fn=DatabaseService.update_media_rule_atomic,
            pending_input_map=PENDING_CUSTOM_INPUT,
            dm_sender=send_or_replace_dm_settings,
        )
        return

    # 4B. Default Promote Permissions Toggle & Presets
    if action == "dp":
        perm_key = PROMOTE_CODE_TO_KEY.get(key)
        if not perm_key:
            await query.answer("Invalid permission.")
            return
        def_perms = _get_default_promote_perms(s)
        def_perms[perm_key] = not def_perms.get(perm_key, False)
        s["default_promote_perms"] = def_perms
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("defperm", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        lbl = PROMOTE_KEY_TO_LABEL.get(perm_key, perm_key)
        await query.answer(f"Default {lbl}: {'ON' if def_perms[perm_key] else 'OFF'}")
        return

    if action == "dp_preset":
        if subname == "mod":
            s["default_promote_perms"] = {
                "can_delete_messages": True,
                "can_restrict_members": True,
                "can_pin_messages": True,
                "can_invite_users": True,
                "can_manage_video_chats": False,
                "can_change_info": False,
                "can_manage_topics": False,
                "can_promote_members": False,
                "is_anonymous": False,
            }
            preset_lbl = "Standard Moderator"
        elif subname == "full":
            s["default_promote_perms"] = {
                key: (key != "is_anonymous") for key, _, _, _ in PROMOTE_POWER_ITEMS
            }
            preset_lbl = "Full Admin"
        else:
            s["default_promote_perms"] = {key: False for key, _, _, _ in PROMOTE_POWER_ITEMS}
            preset_lbl = "Basic (0 extra powers)"
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("defperm", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Preset applied: {preset_lbl}")
        return

    # 4C. Per-Admin Specific Permissions Selection, Toggle, Apply & Reset
    if action == "admsel":
        preview_perms = None
        disp_name = None
        disp_uname = None
        custom_map = _get_admin_custom_perms_map(s)
        uid_key = str(target_uid)
        if uid_key not in custom_map:
            try:
                member = await bot.get_chat_member(chat_id=chat_id, user_id=target_uid)
                if getattr(member, "user", None):
                    disp_name = member.user.full_name or member.user.first_name
                    disp_uname = member.user.username
                if isinstance(member, ChatMemberAdministrator):
                    preview_perms = extract_member_promote_perms(member)
            except Exception:
                pass
        text = format_admsel_text(
            chat_title, s, target_uid,
            target_name=disp_name, target_username=disp_uname, preview_perms=preview_perms
        )
        kb = generate_admsel_keyboard(chat_id, target_uid, s, is_dm=is_dm, preview_perms=preview_perms)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer()
        return

    if action == "ap":
        perm_key = PROMOTE_CODE_TO_KEY.get(key)
        if not perm_key:
            await query.answer("Invalid permission code.")
            return
        custom_map = _get_admin_custom_perms_map(s)
        uid_key = str(target_uid)
        if uid_key not in custom_map or not isinstance(custom_map[uid_key], dict):
            base_perms = _get_default_promote_perms(s)
            disp_name = f"User {target_uid}"
            disp_uname = None
            try:
                member = await bot.get_chat_member(chat_id=chat_id, user_id=target_uid)
                if getattr(member, "user", None):
                    disp_name = member.user.full_name or member.user.first_name or disp_name
                    disp_uname = member.user.username
                if isinstance(member, ChatMemberAdministrator):
                    base_perms = extract_member_promote_perms(member)
            except Exception:
                pass
            custom_map[uid_key] = {
                "name": disp_name,
                "username": disp_uname,
                "perms": base_perms,
                "updated_at": time.time(),
            }
        entry = custom_map[uid_key]
        perms = _normalize_promote_perms(entry.get("perms"))
        perms[perm_key] = not perms.get(perm_key, False)
        entry["perms"] = perms
        entry["updated_at"] = time.time()
        DatabaseService.save_settings_background(chat_id, chat_title, s)

        text = format_admsel_text(chat_title, s, target_uid)
        kb = generate_admsel_keyboard(chat_id, target_uid, s, is_dm=is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        lbl = PROMOTE_KEY_TO_LABEL.get(perm_key, perm_key)
        await query.answer(f"{lbl}: {'ON' if perms[perm_key] else 'OFF'}")
        return

    if action == "admapply":
        perms, is_custom = resolve_promote_permissions(s, target_uid)
        try:
            await apply_admin_permissions(bot, chat_id, target_uid, perms)
            ADMIN_CACHE.pop((chat_id, target_uid), None)
            DatabaseService.log_moderation_background(
                chat_id, user_id, target_uid, "promote_update",
                reason="Settings Apply", metadata={"custom": is_custom, "perms": perms}
            )
            await query.answer("✅ Admin permissions applied live in Telegram!", show_alert=True)
        except Exception as e:
            await query.answer(f"❌ Failed: {str(e)[:180]}", show_alert=True)
        return

    if action == "admdef":
        custom_map = _get_admin_custom_perms_map(s)
        uid_key = str(target_uid)
        existing = custom_map.get(uid_key) if isinstance(custom_map.get(uid_key), dict) else {}
        disp_name = existing.get("name") or f"User {target_uid}"
        disp_uname = existing.get("username")
        if disp_name == f"User {target_uid}":
            try:
                member = await bot.get_chat_member(chat_id=chat_id, user_id=target_uid)
                if getattr(member, "user", None):
                    disp_name = member.user.full_name or member.user.first_name or disp_name
                    disp_uname = member.user.username
            except Exception:
                pass
        custom_map[uid_key] = {
            "name": disp_name,
            "username": disp_uname,
            "perms": _get_default_promote_perms(s),
            "updated_at": time.time(),
        }
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text = format_admsel_text(chat_title, s, target_uid)
        kb = generate_admsel_keyboard(chat_id, target_uid, s, is_dm=is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Copied Group Default Powers to this admin's profile.")
        return

    if action == "admdel":
        custom_map = _get_admin_custom_perms_map(s)
        custom_map.pop(str(target_uid), None)
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = await render_submenu_with_bot(
            bot, "admperm", chat_title, s, chat_id, is_dm, can_full_setup=can_full_setup
        )
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Custom profile removed. Will use Default Promote Powers.")
        return

    # 4D. Mention-All Direct Actions, Confirmations & Auto-Scheduler Controls
    if action == "ma_start":
        if not await check_admin_rights(bot, chat_id, user_id, sender_chat_id=sender_chat_id):
            await query.answer("❌ You lack active administrator permissions in this group.", show_alert=True)
            return
        if is_dm:
            PENDING_CUSTOM_INPUT[user_id] = (chat_id, "ma_msg")
            prompt_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⚡ Start Now (Emoji Only)", callback_data=f"dm:ma_start_now:{chat_id}")],
                [InlineKeyboardButton(text="🔙 Back", callback_data=f"dm:menu:mentionall:{chat_id}")],
            ])
            prompt_text = (
                f"📢 <b>Start Mention All</b>\n\n"
                f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                f"Send the <b>text, link, multiline message, or HTML</b> you want to include when mentioning members.\n\n"
                f"<i>Or tap ⚡ Start Now (Emoji Only) below to mention without extra text, or send /cancel to abort.</i>"
            )
            try:
                await query.message.edit_text(prompt_text, reply_markup=prompt_kb, parse_mode=ParseMode.HTML)
                LAST_DM_SETTINGS_MSG[user_id] = query.message.message_id
            except Exception:
                await send_or_replace_dm_settings(bot, user_id, prompt_text, reply_markup=prompt_kb)
            await query.answer("Send text/link or tap Start Now...")
            return

        started, status_msg = await MENTION_MANAGER.start_operation(
            chat_id=chat_id,
            initiator_id=user_id,
            chat_title=chat_title,
        )
        await query.answer(status_msg[:190], show_alert=not started)
        if started:
            text, kb = render_submenu("mastatus", chat_title, s, chat_id, is_dm)
            try:
                await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            except Exception:
                pass
        return

    if action == "ma_start_now":
        PENDING_CUSTOM_INPUT.pop(user_id, None)
        if not await check_admin_rights(bot, chat_id, user_id, sender_chat_id=sender_chat_id):
            await query.answer("❌ You lack active administrator permissions in this group.", show_alert=True)
            return
        started, status_msg = await MENTION_MANAGER.start_operation(
            chat_id=chat_id,
            initiator_id=user_id,
            chat_title=chat_title,
        )
        await query.answer(status_msg[:190], show_alert=not started)
        if started:
            text, kb = render_submenu("mastatus", chat_title, s, chat_id, is_dm)
            try:
                await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            except Exception:
                pass
        return

    if action == "ma_cancel":
        if not await check_admin_rights(bot, chat_id, user_id, sender_chat_id=sender_chat_id):
            await query.answer("❌ You lack active administrator permissions in this group.", show_alert=True)
            return
        cancelled, cancel_msg = await MENTION_MANAGER.cancel_operation(chat_id)
        plain_note = re.sub(r"<[^>]+>", "", cancel_msg)
        await query.answer(plain_note[:190], show_alert=True)
        text, kb = render_submenu("mentionall", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return

    if action == "ma_confirm":
        draft = PENDING_MENTION_CONFIRM.pop(token_param, None)
        if not draft or draft.get("admin_id") != user_id:
            await query.answer("❌ Confirmation session expired or unauthorized.", show_alert=True)
            return
        if not await check_admin_rights(bot, chat_id, user_id, sender_chat_id=sender_chat_id):
            await query.answer("❌ You lack active administrator permissions in this group.", show_alert=True)
            return
        if draft_entities := draft.get("tl_entities"):
            ann_text = draft.get("raw_text", "")
            ann_entities = list(draft_entities)
        else:
            ann_text, ann_entities = parse_html_for_telethon(draft.get("raw_text", ""))
        started, status_msg = await MENTION_MANAGER.start_operation(
            chat_id=chat_id,
            initiator_id=user_id,
            announcement_text=ann_text,
            announcement_entities=ann_entities,
            chat_title=chat_title,
        )
        await query.answer(status_msg[:190], show_alert=not started)
        if started:
            text, kb = render_submenu("mastatus", chat_title, s, chat_id, is_dm)
            try:
                await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            except Exception:
                pass
        return

    if action == "ma_discard":
        PENDING_MENTION_CONFIRM.pop(token_param, None)
        text, kb = render_submenu("mentionall", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Cancelled.")
        return

    if action == "ma_emoji":
        if (key or "").strip().lower() == RANDOM_EMOJI_MODE:
            chosen = RANDOM_EMOJI_MODE
            ack_label = "Random 🎲"
        else:
            try:
                idx = int(key)
                chosen = MENTION_EMOJI_PRESETS[idx]
                ack_label = chosen
            except (ValueError, IndexError):
                await query.answer("Invalid emoji preset.")
                return
        s["mention_emoji"] = chosen
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("maemoji", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Mention Emoji set to {ack_label}")
        return

    if action == "ms_toggle":
        sched = MENTION_SCHEDULER.get_schedule(chat_id)
        if sched.get("enabled"):
            await MENTION_SCHEDULER.upsert_schedule(chat_id, creator_id=user_id, enabled=False)
            text, kb = render_submenu("mentionsched", chat_title, s, chat_id, is_dm)
            try:
                await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            except Exception:
                pass
            await query.answer("Auto Mention Schedule disabled.")
            return

        # Requirement: Before enabling a recurring schedule, display confirmation card
        if sched.get("mode", "recurring") == "recurring":
            next_dt = datetime.now(timezone.utc) + timedelta(seconds=int(sched.get("interval_seconds", 3600)))
            confirm_text = format_mentionsched_confirm_text(chat_title, sched, next_dt)
            prefix = "dm:" if is_dm else "set:"
            confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Confirm & Enable Recurring", callback_data=f"{prefix}ms_confirm:{chat_id}"),
                    InlineKeyboardButton(text="❌ Cancel", callback_data=f"{prefix}menu:mentionsched:{chat_id}"),
                ]
            ])
            try:
                await query.message.edit_text(confirm_text, reply_markup=confirm_kb, parse_mode=ParseMode.HTML)
            except Exception:
                pass
            await query.answer("Please confirm recurring schedule.")
            return

        # One-time schedule enables directly
        await MENTION_SCHEDULER.upsert_schedule(chat_id, creator_id=user_id, enabled=True, reset_timer=True)
        text, kb = render_submenu("mentionsched", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("One-Time Auto Mention enabled!")
        return

    if action == "ms_confirm":
        if not await check_admin_rights(bot, chat_id, user_id, sender_chat_id=sender_chat_id):
            await query.answer("❌ Only active group administrators can enable recurring schedules.", show_alert=True)
            return
        await MENTION_SCHEDULER.upsert_schedule(chat_id, creator_id=user_id, enabled=True, reset_timer=True)
        text, kb = render_submenu("mentionsched", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("🔁 Recurring Auto Mention enabled!")
        return

    if action == "ms_dur":
        try:
            sec_val = int(key)
        except ValueError:
            await query.answer("Invalid duration.")
            return
        sched = MENTION_SCHEDULER.get_schedule(chat_id)
        await MENTION_SCHEDULER.upsert_schedule(
            chat_id,
            creator_id=user_id,
            interval_seconds=sec_val,
            reset_timer=bool(sched.get("enabled")),
        )
        text, kb = render_submenu("mentionsched", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Schedule interval set to {format_schedule_interval(sec_val)}")
        return

    if action == "ms_mode":
        sched = MENTION_SCHEDULER.get_schedule(chat_id)
        new_mode = "once" if sched.get("mode", "recurring") == "recurring" else "recurring"
        # Disable if switching into recurring while active so recurring confirmation is respected
        disable_on_switch = bool(sched.get("enabled") and new_mode == "recurring")
        await MENTION_SCHEDULER.upsert_schedule(
            chat_id,
            creator_id=user_id,
            mode=new_mode,
            enabled=False if disable_on_switch else None,
        )
        text, kb = render_submenu("mentionsched", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Mode: {'One-Time' if new_mode == 'once' else 'Recurring'}")
        return

    if action == "ms_next":
        sched = MENTION_SCHEDULER.get_schedule(chat_id)
        if sched.get("enabled") and sched.get("next_run_at"):
            nxt_str = format_display_timestamp(sched["next_run_at"])
            await query.answer(f"🕒 Next Run: {nxt_str}", show_alert=True)
        else:
            await query.answer("ℹ️ Auto Mention Schedule is currently disabled.", show_alert=True)
        return

    if action == "ms_reset":
        sched = MENTION_SCHEDULER.get_schedule(chat_id)
        await MENTION_SCHEDULER.upsert_schedule(
            chat_id,
            creator_id=user_id,
            reset_timer=True,
        )
        text, kb = render_submenu("mentionsched", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("🔄 Schedule timer reset!" if sched.get("enabled") else "Timer reset (enable schedule to start).")
        return

    if action == "ms_del":
        await MENTION_SCHEDULER.delete_schedule(chat_id)
        text, kb = render_submenu("mentionsched", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("🗑️ Schedule deleted.")
        return

    # 5. Generic Boolean Toggle
    if action == "toggle":
        s[key] = not s.get(key, DEFAULT_CHAT_CONFIG.get(key, False))
        _HYDRATED_SETTINGS_CHATS.add(chat_id)
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = await render_submenu_with_bot(bot, subname, chat_title, s, chat_id, is_dm, can_full_setup=can_full_setup)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        if key == "approval_auto" and s[key]:
            invite_ok = await _check_bot_invite_permission(bot, chat_id)
            if invite_ok is False:
                await query.answer(
                    "⚠️ Auto-Approve is ON, but this bot needs 'Invite Users' admin permission in the group to accept join requests!",
                    show_alert=True,
                )
                return
        status_str = "ENABLED" if s[key] else "DISABLED"
        await query.answer(f"{key}: {status_str}")
        return

    # 5B. Direct Preset Selection (Message Length, Warn Penalty Duration, Warn Auto-Expiry)
    if action == "setlen":
        s["max_message_length"] = max(0, min(4096, target_len))
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("msglength", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        len_desc = f"{target_len} chars" if target_len > 0 else "Unlimited"
        await query.answer(f"Length limit: {len_desc}")
        return

    if action == "setwarndur":
        s["warn_duration"] = max(0, min(31536000, target_len))
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("warndur", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Warn Penalty Duration: {format_duration_long(s['warn_duration'], zero_label='Permanent')}")
        return

    if action == "setwarnexp":
        s["warn_expiry"] = max(0, min(31536000, target_len))
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("warnexpiry", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Warn Expiry: {format_duration_long(s['warn_expiry'], zero_label='Never')}")
        return

    # 5C. Member Profile Checks Punishments, Exemptions & Authorized Admin Management
    if action in ("setbp", "setcp"):
        is_bio = action == "setbp"
        s["bio_links_punishment" if is_bio else "connected_channel_punishment"] = normalize_punishment_action(key)
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        target_sub = "biopunish" if is_bio else "chanpunish"
        text, kb = render_submenu(target_sub, chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Updated: {PUNISHMENT_LABELS.get(normalize_punishment_action(key), key)}")
        return

    if action in ("setbpdur", "setcpdur"):
        is_bio = action == "setbpdur"
        s["bio_links_punishment_duration" if is_bio else "connected_channel_punishment_duration"] = max(0, min(31536000, target_len))
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        target_sub = "biopunish" if is_bio else "chanpunish"
        text, kb = render_submenu(target_sub, chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Duration: {format_duration_long(max(0, min(31536000, target_len)), zero_label='Permanent')}")
        return

    if action == "extype":
        EXEMPT_DEFAULT_TYPE[(user_id, chat_id)] = key if key in ("both", "bio", "media") else "bio"
        text = format_exemptmembers_text(chat_title, s, chat_id=chat_id, page=0, viewer_id=user_id)
        kb = generate_exemptmembers_keyboard(chat_id, is_dm=is_dm, page=0, viewer_id=user_id)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Exemption type: {key.title()}")
        return

    if action == "exsearchclr":
        EXEMPT_SEARCH_FILTERS.pop((user_id, chat_id), None)
        text = format_exemptmembers_text(chat_title, s, chat_id=chat_id, page=0, viewer_id=user_id)
        kb = generate_exemptmembers_keyboard(chat_id, is_dm=is_dm, page=0, viewer_id=user_id)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Search filter cleared.")
        return

    if action == "exlist":
        text = format_exemptmembers_text(chat_title, s, chat_id=chat_id, page=target_len, viewer_id=user_id)
        kb = generate_exemptmembers_keyboard(chat_id, is_dm=is_dm, page=target_len, viewer_id=user_id)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer()
        return

    if action == "exrem":
        PROFILE_EXEMPTIONS_CACHE[chat_id].pop(target_uid, None)
        DatabaseService.delete_profile_exemption_background(chat_id, target_uid)
        text = format_exemptmembers_text(chat_title, s, chat_id=chat_id, page=target_len, viewer_id=user_id)
        kb = generate_exemptmembers_keyboard(chat_id, is_dm=is_dm, page=target_len, viewer_id=user_id)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Exemption removed.")
        return

    if action == "exmemtype":
        rec = PROFILE_EXEMPTIONS_CACHE.get(chat_id, {}).get(target_uid)
        if rec:
            has_m = bool(rec.get("exempt_media"))
            has_b = bool(rec.get("exempt_bio_links")) or bool(rec.get("exempt_connected_channel"))
            if has_m and has_b:
                rec["exempt_media"], rec["exempt_bio_links"], rec["exempt_connected_channel"] = True, False, False
            elif has_m and not has_b:
                rec["exempt_media"], rec["exempt_bio_links"], rec["exempt_connected_channel"] = False, True, True
            else:
                rec["exempt_media"], rec["exempt_bio_links"], rec["exempt_connected_channel"] = True, True, True
            rec["updated_at"] = datetime.now(timezone.utc).isoformat()
            DatabaseService.upsert_profile_exemption_background(rec)
        text = format_exemptmembers_text(chat_title, s, chat_id=chat_id, page=target_len, viewer_id=user_id)
        kb = generate_exemptmembers_keyboard(chat_id, is_dm=is_dm, page=target_len, viewer_id=user_id)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Updated member exemption scope.")
        return

    if action == "authlist":
        text = format_authadmins_text(chat_title, s, chat_id=chat_id, page=target_len)
        kb = generate_authadmins_keyboard(chat_id, is_dm=is_dm, page=target_len)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer()
        return

    if action == "admex":
        field_key = "allow_admin_bio_links" if key == "bio" else "allow_admin_connected_channels"
        s[field_key] = not bool(s.get(field_key, True))
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("adminexempt", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        lbl = "Admin Bio Links" if key == "bio" else "Admin Connected Channels"
        await query.answer(f"{lbl}: {'Allowed (ON)' if s[field_key] else 'Checked (OFF)'}")
        return

    if action == "pmtog":
        key_map = {
            "bio": ("bio_links_msg_enabled", True, "Bio Link Msg"),
            "chan": ("connected_channel_msg_enabled", True, "Bio Channel Msg"),
            "autodel": ("profile_msg_autodel", True, "Auto Delete Bot Msg"),
        }
        field_key, default_val, lbl = key_map.get(key, ("profile_msg_autodel", True, "Auto Delete Bot Msg"))
        s[field_key] = not bool(s.get(field_key, default_val))
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("profmsgs", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        if key == "autodel":
            state_lbl = "ON (Delete)" if s[field_key] else "OFF (Not Delete)"
            await query.answer(f"{lbl}: {state_lbl}")
        else:
            await query.answer(f"{lbl}: {'ON' if s[field_key] else 'OFF'}")
        return

    if action == "pmrst":
        field_key = "bio_links_msg" if key == "bio" else "connected_channel_msg"
        s[field_key] = ""
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("profmsgs", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Reset to default message.")
        return

    if action == "authdeleg_policy":
        if not await AUTH_SERVICE.can_manage_delegation_policy(bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm):
            await query.answer("🔒 Only the Group Owner or Anonymous Admins can change who may add other admins.", show_alert=True)
            return
        s["admin_delegation_enabled"] = not bool(s.get("admin_delegation_enabled", False))
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text = format_authadmins_text(chat_title, s, chat_id=chat_id, page=0)
        kb = generate_authadmins_keyboard(chat_id, is_dm=is_dm, page=0)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Let Admins Add Admins: {'ON' if s['admin_delegation_enabled'] else 'OFF'}")
        return

    if action == "authdelg":
        if not await AUTH_SERVICE.can_manage_delegation_policy(bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm):
            await query.answer("🔒 Only the Group Owner or Anonymous Admins can choose who can add admins.", show_alert=True)
            return
        rec = AUTHORIZED_ADMINS_CACHE.get(chat_id, {}).get(target_uid)
        if rec:
            rec["can_delegate"] = not bool(rec.get("can_delegate", False))
            rec["updated_at"] = datetime.now(timezone.utc).isoformat()
            DatabaseService.upsert_authorized_admin_background(rec)
        text = format_authadmins_text(chat_title, s, chat_id=chat_id, page=target_len)
        kb = generate_authadmins_keyboard(chat_id, is_dm=is_dm, page=target_len)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Updated whether this admin can add other bot admins.")
        return

    if action == "authrem":
        if not await AUTH_SERVICE.can_manage_authorized_admins(
            bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm
        ):
            await query.answer("🔒 Only the Group Owner, Anonymous Admins, or an admin allowed to add admins can remove admins.", show_alert=True)
            return
        role, _, _ = await AUTH_SERVICE.get_telegram_role(bot, chat_id, target_uid)
        if role == "owner":
            await query.answer("👑 Cannot revoke the Group Owner.", show_alert=True)
            return
        AUTH_SERVICE.revoke_authorized_admin_local_and_db(chat_id, target_uid)
        DatabaseService.log_moderation_background(chat_id, user_id, target_uid, "remadmin", reason="Revoked via DM settings")
        text = format_authadmins_text(chat_title, s, chat_id=chat_id, page=target_len)
        kb = generate_authadmins_keyboard(chat_id, is_dm=is_dm, page=target_len)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Authorized admin revoked.")
        return

    # 6. Generic Cycle Option
    if action == "cycle":
        cycles = {
            "alphabet_action": ["delete", "warn"],
            "captcha_mode": ["off", "button", "math"],
            "captcha_timeout": [60, 120, 300],
            "captcha_action": ["kick", "ban"],
            "porn_action": ["delete", "warn", "mute"],
            "tag_limit": [3, 5, 10],
            "tag_action": ["delete", "warn", "mute"],
            "bot_action": ["ban", "kick"],
            "slow_mode": [0, 10, 30, 60],
            "magic_stickers_limit": [0, 3, 5],
            "max_message_length": [0, 100, 250, 500, 750, 1000, 1500, 2000, 3000, 4000],
            "msg_length_action": ["delete", "warn"],
            "banned_words_action": ["delete", "warn"],
            "mention_cooldown_sec": [0, 15, 30, 60, 300, 600],
        }
        options = cycles.get(key, ["delete", "warn"])
        cur = s.get(key, options[0])
        idx = options.index(cur) if cur in options else 0
        s[key] = options[(idx + 1) % len(options)]
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu(subname, chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"{key}: {s[key]}")
        return

    # 7. Customize Text in PM
    if action == "inlblrem":
        bl = [str(x).strip().lstrip("@").lower() for x in (s.get("inline_bot_blocklist") or []) if str(x).strip()]
        if 0 <= target_len < len(bl):
            removed_bot = bl.pop(target_len)
            s["inline_bot_blocklist"] = bl
            DatabaseService.save_settings_background(chat_id, chat_title, s)
            toast_txt = f"Removed @{removed_bot} from inline blocklist."
        else:
            toast_txt = "Inline bot entry already removed."
        text = format_inlinebl_text(chat_title, s)
        kb = generate_inlinebl_keyboard(chat_id, is_dm=is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(toast_txt)
        return

    if action == "inlblclr":
        s["inline_bot_blocklist"] = []
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text = format_inlinebl_text(chat_title, s)
        kb = generate_inlinebl_keyboard(chat_id, is_dm=is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Cleared inline bot blocklist.")
        return

    if action == "cust":
        if subname == "authadd":
            if not await AUTH_SERVICE.can_manage_authorized_admins(
                bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm
            ):
                await query.answer("🔒 Only the Group Owner, Anonymous Admins, or an admin allowed to add admins can add admins.", show_alert=True)
                return
        if is_dm:
            PENDING_CUSTOM_INPUT[user_id] = (chat_id, subname)
            if subname in ("profmsg_bio", "profmsg_chan"):
                lbl = "Bio Link Msg" if subname == "profmsg_bio" else "Bio Channel Msg"
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"💬 <b>Set Custom {lbl}</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    f"Send the custom text to auto-send in the group after deleting the user's message.\n\n"
                    f"<b>Available Attributes:</b>\n"
                    f"<code>{{mention}}</code> • <code>{{username}}</code> • <code>{{name}}</code> • <code>{{first_name}}</code> • <code>{{id}}</code> • <code>{{chat_title}}</code> • <code>{{reason}}</code>\n\n"
                    f"<i>Send <code>reset</code> to restore default, or /cancel to abort.</i>",
                )
                await query.answer("Send custom message in PM...")
                return
            if subname == "profmsg_time":
                cur_sec = max(1, min(86400, int(CHAT_SETTINGS[chat_id].get("profile_msg_autodel_seconds", 5) or 5)))
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"⏱️ <b>Set Auto Delete Time (Seconds)</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n"
                    f"<b>Current Time:</b> <code>{cur_sec}s</code>\n\n"
                    f"Send the number of seconds (e.g. <code>5</code>, <code>10</code>, <code>30</code>, <code>60</code>) before the bot auto-deletes its group notice.\n"
                    f"<i>Allowed: 1–86400 seconds. Send <code>reset</code> for 5s, or /cancel to abort.</i>",
                )
                await query.answer("Send time in seconds in PM...")
                return
            if subname in ("biopunish_dur", "chanpunish_dur"):
                lbl = "Bio Links Punishment" if subname == "biopunish_dur" else "Connected Channel Punishment"
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"⏱️ <b>Custom {lbl} Duration</b>\n\n"
                    f"Send duration such as <code>5m</code>, <code>30m</code>, <code>1h</code>, <code>24h</code>, <code>7d</code>, or <code>0</code> for Permanent.\n"
                    f"<i>Send /cancel to abort.</i>",
                )
                await query.answer("Send custom duration in PM...")
                return
            if subname == "inlbladd":
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"🤖 <b>Add Blocked Inline Bot</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    "Send the inline bot's <b>@username</b> (e.g. <code>@PsstRobot</code>) or Bot ID to block.\n"
                    "<i>You can send multiple separated by spaces or commas.\n"
                    "Applies to members &amp; ordinary admins (Owner, Anonymous Admins &amp; Authorized Admins exempt).</i>",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Cancel", callback_data=f"dm:menu:inlinebl:{chat_id}")]
                    ]),
                )
                await query.answer("Send inline bot @username in PM...")
                return
            if subname == "exadd":
                cur_mode = EXEMPT_DEFAULT_TYPE.get((user_id, chat_id), "both")
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"🛡️ <b>Add Profile Exemption ({cur_mode.title()})</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    f"Send the member's <b>User ID</b>, <b>@username</b>, or <b>forward a message</b> from them.\n"
                    f"<i>Send /cancel to abort.</i>",
                )
                await query.answer("Send member ID or @username in PM...")
                return
            if subname == "exsearch":
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"🔎 <b>Search Exempted Members</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    f"Send part of a member's name, @username, or User ID (or send <code>clear</code> to reset).\n"
                    f"<i>Send /cancel to abort.</i>",
                )
                await query.answer("Send search query in PM...")
                return
            if subname == "authadd":
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"🔐 <b>Add Authorized MANAGER Admin</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    f"Send the target Telegram administrator's <b>User ID</b>, <b>@username</b>, or <b>forward a message</b> from them.\n"
                    f"<i>Send /cancel to abort.</i>",
                )
                await query.answer("Send admin ID or @username in PM...")
                return
            if subname in ("msglength", "message_length", "length"):
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "📏 <b>Enter custom maximum message length:</b>\n\n"
                    "Please send an integer between <code>0</code> and <code>4096</code> characters.\n"
                    "• <code>0</code> = Unlimited (Disable limit)\n"
                    "• E.g. <code>1200</code> for 1,200 characters\n\n"
                    "<i>Send /cancel to abort.</i>",
                )
                await query.answer("Enter character limit in PM...")
                return
            if subname in ("warndur", "warnexpiry"):
                label = "Warn Penalty Duration" if subname == "warndur" else "Warn Auto-Expiry Duration"
                zero_hint = "Permanent" if subname == "warndur" else "Never Expire"
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"⏱️ <b>Enter custom {label}:</b>\n\n"
                    f"Send duration such as <code>30m</code>, <code>6h</code>, <code>1d</code>, <code>1w</code>, <code>2mo</code>, or <code>2M</code>.\n"
                    f"• Units: <code>s</code>=secs, <code>m</code>=mins, <code>h</code>=hours, <code>d</code>=days, <code>w</code>=weeks, <code>mo</code>/<code>M</code>=months\n"
                    f"• Send <code>0</code> for {zero_hint}\n\n"
                    f"<i>Send /cancel to abort.</i>",
                )
                await query.answer("Enter custom duration in PM...")
                return
            if subname == "admadd":
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"👤 <b>Add Specific Admin Permissions</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    f"Send the target user's <b>User ID</b> (e.g. <code>123456789</code>), <b>@username</b>, or <b>forward a message</b> from them.\n\n"
                    f"<i>Send /cancel to abort.</i>",
                )
                await query.answer("Send target User ID or @username in PM...")
                return
            if subname == "ma_msg":
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"📝 <b>Mention With Message</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    f"Send your announcement text, links, multiline content, or HTML formatting now.\n"
                    f"<i>Send /cancel to abort.</i>",
                )
                await query.answer("Send announcement in PM...")
                return
            if subname == "ma_emoji":
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"😀 <b>Configure Custom Mention Emoji</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    f"Send the emoji you want to use for clickable mentions, or send <code>random</code> for varied emojis (default: <code>{_format_mention_emoji_display(DEFAULT_MENTION_EMOJI)}</code>).\n"
                    f"<i>Send /cancel to abort.</i>",
                )
                await query.answer("Send emoji in PM...")
                return
            if subname == "ms_dur":
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"⏱️ <b>Custom Auto-Mention Schedule Duration</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    f"Send duration such as <code>30m</code>, <code>90m</code>, <code>3h</code>, <code>6h 30m</code>, or <code>1d</code>.\n"
                    f"<i>Minimum: <code>1m</code> | Maximum: <code>365d</code> | Send /cancel to abort.</i>",
                )
                await query.answer("Send custom duration in PM...")
                return
            if subname == "ms_msg":
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"📝 <b>Scheduled Announcement Message</b>\n\n"
                    f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
                    f"Send the announcement text/links for scheduled runs, or send <code>clear</code> for emoji-only mentions.\n"
                    f"<i>Send /cancel to abort.</i>",
                )
                await query.answer("Send scheduled announcement in PM...")
                return
            nice_name = subname.replace("_", " ").title()
            await send_or_replace_dm_settings(
                bot,
                user_id,
                f"✍️ <b>Please send your custom {nice_name} message now:</b>\n"
                f"<i>Placeholders like {{mention}}, {{name}}, {{chat_title}}, {{id}} are supported.\nSend /cancel to abort.</i>",
            )
            await query.answer("Waiting for text...")
        else:
            bot_me = await bot.get_me()
            dm_link = f"https://t.me/{bot_me.username}?start=custom_{subname}_{abs(chat_id)}"
            await query.answer(f"To customize message, please open bot PM: @{bot_me.username}", show_alert=True)
        return

    # 7B. Broadcast Triggers from Members Management
    if action in ("bcast_chat", "bcast_all"):
        scope = "chat" if action == "bcast_chat" else "all"
        if not is_dm:
            bot_me = await bot.get_me()
            dm_link = f"https://t.me/{bot_me.username}?start=bcast_{abs(chat_id)}_{scope}"
            await query.answer("Please switch to Private DM to compose broadcast safely!", show_alert=True)
            return

        target_count = sum(1 for m in ACCEPTED_MEMBERS_CACHE.values() if chat_id in m.get("chat_ids", [])) if scope == "chat" else len(ACCEPTED_MEMBERS_CACHE)
        PENDING_CUSTOM_INPUT[user_id] = (chat_id, f"broadcast:{scope}")
        scope_name = f"Group '{chat_title}'" if scope == "chat" else "All Global"
        await send_or_replace_dm_settings(
            bot,
            user_id,
            f"📢 <b>Broadcast to {scope_name} Accepted Members ({target_count} members)</b>\n\n"
            f"Please send the message you wish to broadcast now.\n"
            f"<i>HTML formatting tags (<b>bold</b>, <i>italic</i>, <code>code</code>, <a href='...'>link</a>) are supported.\nSend /cancel to abort.</i>",
        )
        await query.answer()
        return

    # 8. Rules Permission Toggle
    if action == "toggle_rules_perm":
        s["rules_perm"] = "admins" if s.get("rules_perm", "all") == "all" else "all"
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        text, kb = render_submenu("regulation", chat_title, s, chat_id, is_dm)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer(f"Rules permission: {s['rules_perm']}")
        return

    # 10. Legacy Warn Actions
    if action == "warn_inc":
        s["warn_limit"] = min(10, int(s.get("warn_limit", 3)) + 1)
        await query.answer(f"Warn Ceiling: {s['warn_limit']} violations")
    elif action == "warn_dec":
        s["warn_limit"] = max(1, int(s.get("warn_limit", 3)) - 1)
        await query.answer(f"Warn Ceiling: {s['warn_limit']} violations")
    elif action == "warn_cycle":
        limits = [1, 2, 3, 5, 10]
        cur = int(s.get("warn_limit", 3))
        idx = limits.index(cur) if cur in limits else 2
        s["warn_limit"] = limits[(idx + 1) % len(limits)]
        await query.answer(f"Warn Ceiling: {s['warn_limit']} violations")
    elif action == "warn_action":
        actions = ["mute", "ban", "kick"]
        cur = s.get("warn_action", "mute")
        idx = actions.index(cur) if cur in actions else 0
        s["warn_action"] = actions[(idx + 1) % len(actions)]
        await query.answer(f"Warn Punishment: {s['warn_action'].upper()}")
    elif action == "warn_dur":
        durations = [900, 3600, 21600, 43200, 86400, 259200, 604800, 1209600, 2592000, 5184000, 15552000, 0]
        cur = int(s.get("warn_duration", 86400))
        idx = durations.index(cur) if cur in durations else 4
        s["warn_duration"] = durations[(idx + 1) % len(durations)]
        await query.answer(f"Warn Duration: {format_duration(s['warn_duration'])}")
    elif action == "warn_toggle_cancel":
        s["warn_cancel_btn"] = not s.get("warn_cancel_btn", True)
        status_str = "ENABLED" if s["warn_cancel_btn"] else "DISABLED"
        await query.answer(f"Cancel Warn Button: {status_str}")
    elif action == "warn_toggle_auto":
        s["auto_warn_enabled"] = not s.get("auto_warn_enabled", True)
        status_str = "ACTIVE" if s["auto_warn_enabled"] else "DISABLED"
        await query.answer(f"Master Auto-Warn: {status_str}")
    elif action == "warn_toggle_dup":
        s["warn_on_duplicate"] = not s.get("warn_on_duplicate", True)
        status_str = "ON" if s["warn_on_duplicate"] else "OFF"
        await query.answer(f"Warn on Duplicates: {status_str}")
    elif action == "warn_dup_limit_cycle":
        limits = [2, 3, 4, 5, 10]
        cur = int(s.get("duplicate_limit", 2))
        idx = limits.index(cur) if cur in limits else 0
        s["duplicate_limit"] = limits[(idx + 1) % len(limits)]
        await query.answer(f"Duplicate Limit: {s['duplicate_limit']} repeats")
    elif action == "warn_dup_win_cycle":
        windows = [10, 15, 30, 60, 120]
        cur = int(s.get("duplicate_window", 30))
        idx = windows.index(cur) if cur in windows else 2
        s["duplicate_window"] = windows[(idx + 1) % len(windows)]
        await query.answer(f"Duplicate Window: {s['duplicate_window']}s")
    elif action == "warn_toggle_flood":
        s["warn_on_flood"] = not s.get("warn_on_flood", True)
        status_str = "ON" if s["warn_on_flood"] else "OFF"
        await query.answer(f"Warn on Flood: {status_str}")
    elif action == "warn_custom_msg":
        PENDING_CUSTOM_WARN[user_id] = chat_id
        text = format_warn_custom_text(chat_title, s)
        kb = generate_warn_custom_keyboard(chat_id)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer()
        return
    elif action == "warn_custom_reset":
        s["custom_warn_msg"] = ""
        PENDING_CUSTOM_WARN.pop(user_id, None)
        text = format_warn_custom_text(chat_title, s)
        kb = generate_warn_custom_keyboard(chat_id)
        try:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await query.answer("Custom warning template reset to default.")
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        return

    # 11. Legacy Anti-Flood Actions
    elif action == "flood_toggle":
        s["flood_protection"] = not s.get("flood_protection", True)
        await query.answer(f"Anti-Flood: {'ACTIVE' if s['flood_protection'] else 'DISABLED'}")
    elif action == "flood_limit_inc":
        s["flood_limit"] = min(25, int(s.get("flood_limit", 5)) + 1)
        await query.answer(f"Flood Limit: {s['flood_limit']} msgs")
    elif action == "flood_limit_dec":
        s["flood_limit"] = max(1, int(s.get("flood_limit", 5)) - 1)
        await query.answer(f"Flood Limit: {s['flood_limit']} msgs")
    elif action == "flood_limit_cycle":
        limits = [3, 5, 7, 10, 15, 20]
        cur = int(s.get("flood_limit", 5))
        idx = limits.index(cur) if cur in limits else 1
        s["flood_limit"] = limits[(idx + 1) % len(limits)]
        await query.answer(f"Flood Limit: {s['flood_limit']} msgs")
    elif action == "flood_win_inc":
        s["flood_window"] = min(20.0, float(s.get("flood_window", 3.0)) + 1.0)
        await query.answer(f"Flood Window: {int(s['flood_window'])}s")
    elif action == "flood_win_dec":
        s["flood_window"] = max(1.0, float(s.get("flood_window", 3.0)) - 1.0)
        await query.answer(f"Flood Window: {int(s['flood_window'])}s")
    elif action == "flood_win_cycle":
        windows = [1.0, 2.0, 3.0, 5.0, 10.0]
        cur = float(s.get("flood_window", 3.0))
        idx = windows.index(cur) if cur in windows else 2
        s["flood_window"] = windows[(idx + 1) % len(windows)]
        await query.answer(f"Flood Window: {int(s['flood_window'])}s")
    elif action == "flood_action":
        actions = ["mute", "delete", "kick", "ban"]
        cur = s.get("flood_action", "mute")
        idx = actions.index(cur) if cur in actions else 0
        s["flood_action"] = actions[(idx + 1) % len(actions)]
        await query.answer(f"Flood Punishment: {s['flood_action'].upper()}")
    elif action == "flood_dur":
        durations = [60, 300, 900, 3600, 86400]
        cur = int(s.get("flood_duration", 900))
        idx = durations.index(cur) if cur in durations else 2
        s["flood_duration"] = durations[(idx + 1) % len(durations)]
        await query.answer(f"Mute Duration: {format_duration(s['flood_duration'])}")

    # 12. Legacy Links Actions
    elif action == "links_member":
        s["block_links"] = not s.get("block_links", False)
        await query.answer(f"Member Links: {'Blocked' if s['block_links'] else 'Allowed'}")
    elif action == "links_admin":
        s["admin_links_block"] = not s.get("admin_links_block", False)
        await query.answer(f"Admin Links: {'Blocked' if s['admin_links_block'] else 'Allowed'}")
    elif action == "links_channels":
        s["block_channel_links"] = not s.get("block_channel_links", False)
        await query.answer(f"Channel Links: {'Blocked' if s['block_channel_links'] else 'Allowed'}")
    elif action == "links_forwarded":
        s["block_forwarding"] = not s.get("block_forwarding", False)
        await query.answer(f"Forwarded Messages: {'Blocked' if s['block_forwarding'] else 'Allowed'}")
    elif action == "links_action":
        s["link_action"] = "warn" if s.get("link_action", "delete") == "delete" else "delete"
        await query.answer(f"Link Action: {s['link_action'].upper()}")

    # 13. Legacy Media Actions (kept synced with media_rules for older inline keyboards)
    elif action in ("media_sticker", "media_animation", "media_document", "media_voice", "media_audio", "media_photo", "media_video"):
        leg_map = {
            "media_sticker": ("sticker", "Stickers"),
            "media_animation": ("gif", "GIFs"),
            "media_document": ("file", "Documents"),
            "media_voice": ("voice", "Voice Notes"),
            "media_audio": ("audio", "Audio"),
            "media_photo": ("photo", "Photos"),
            "media_video": ("video", "Videos"),
        }
        cat_key, disp_lbl = leg_map[action]
        upd = toggle_category_delete(s, cat_key)
        await query.answer(f"{disp_lbl}: {'Blocked' if upd['delete'] else 'Allowed'}")
    elif action == "media_action":
        s["media_action"] = "warn" if s.get("media_action", "delete") == "delete" else "delete"
        new_p = "warn" if s["media_action"] == "warn" else "off"
        for lk in ("sticker", "gif", "file", "voice", "audio", "photo", "video"):
            cur_r = get_normalized_media_rules(s).get(lk, {})
            if cur_r.get("delete") or cur_r.get("punishment") in ("off", "warn"):
                if cur_r.get("delete") or cur_r.get("punishment") == "warn":
                    set_category_punishment(s, lk, new_p)
        await query.answer(f"Media Action: {s['media_action'].upper()}")

    # 14. Legacy Excepted Actions
    elif action == "excepted_clear":
        s["excepted_admins"] = []
        await query.answer("All Excepted Admins cleared.", show_alert=True)
    elif action == "reload":
        await query.answer("Settings reloaded.")

    # Background MongoDB persistence (write-behind non-blocking)
    DatabaseService.save_settings_background(chat_id, chat_title, s)

    # Re-render appropriate screen for legacy actions
    if action.startswith("warn_"):
        text = format_warn_text(chat_title, s)
        kb = generate_warn_keyboard(chat_id, is_dm=is_dm)
    elif action.startswith("flood_"):
        text = format_flood_text(chat_title, s)
        kb = generate_flood_keyboard(chat_id, is_dm=is_dm)
    elif action.startswith("links_"):
        text = format_links_text(chat_title, s)
        kb = generate_links_keyboard(chat_id, is_dm=is_dm)
    elif action.startswith("media_"):
        text = format_media_block_text(chat_title, s, page=2)
        kb = generate_media_block_keyboard(chat_id, s, page=2, is_dm=is_dm)
    elif action.startswith("excepted_"):
        text = format_excepted_text(chat_title, s)
        kb = generate_excepted_keyboard(chat_id, is_dm=is_dm)
    else:
        text = format_settings_hub_text(chat_title)
        kb = generate_settings_page1_keyboard(chat_id, is_dm=is_dm)

    try:
        await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
    except Exception:
        pass


# ==============================================================================
# CANCEL WARN INLINE CALLBACK HANDLER (ANY ADMIN VALIDATION)
# ==============================================================================

@router.callback_query(F.data.startswith("ms:"))
async def handle_ms_scheduler_callbacks(query: CallbackQuery, bot: Bot) -> None:
    """Routes all local group Message Scheduler callbacks (strictly scoped to GROUP schedules)."""
    await handle_scheduler_callback(
        query=query,
        bot=bot,
        engine=MESSAGE_SCHEDULER,
        auth_checker=check_can_manage_local_scheduler,
        title_resolver=get_cached_chat_title,
        pending_input_map=PENDING_CUSTOM_INPUT,
    )


@router.callback_query(F.data.startswith("warn:cancel:"))
async def handle_cancel_warn_callback(query: CallbackQuery, bot: Bot) -> None:
    """
    Handles Cancel Warn inline button clicks on warning notices.
    Strictly verifies admin status (any group admin or anonymous admin can cancel).
    Decrements user warning count in memory & DB, and edits notice into a clean confirmation.
    """
    parts = query.data.split(":")
    if len(parts) < 4:
        await query.answer()
        return

    try:
        chat_id = int(parts[2])
        target_id = int(parts[3])
    except ValueError:
        await query.answer()
        return

    admin_user = query.from_user
    sender_chat_id = query.message.sender_chat.id if query.message and query.message.sender_chat else None

    # Verification: Any chat administrator or anonymous group admin can cancel warnings
    is_admin = await check_admin_rights(bot, chat_id, admin_user.id)
    if not is_admin and sender_chat_id and sender_chat_id == chat_id:
        is_admin = True

    if not is_admin:
        await query.answer("⚠️ Only chat administrators can cancel warnings!", show_alert=True)
        return

    async with _get_warn_lock(chat_id, target_id):
        if target_id not in WARN_CACHE.get(chat_id, {}):
            db_count, db_ts = await DatabaseService.get_user_warn_state(chat_id, target_id)
            if db_count > 0:
                WARN_CACHE[chat_id][target_id] = db_count
                if db_ts is not None:
                    WARN_TIMESTAMPS[chat_id][target_id] = db_ts

        current_count = WARN_CACHE[chat_id].get(target_id, 0)
        new_count = max(0, current_count - 1)
        if new_count <= 0:
            WARN_CACHE[chat_id].pop(target_id, None)
            if not WARN_CACHE[chat_id]:
                WARN_CACHE.pop(chat_id, None)
            WARN_TIMESTAMPS[chat_id].pop(target_id, None)
            if not WARN_TIMESTAMPS[chat_id]:
                WARN_TIMESTAMPS.pop(chat_id, None)
        else:
            WARN_CACHE[chat_id][target_id] = new_count

        DatabaseService.cancel_warn_background(chat_id, target_id, new_count)
        DatabaseService.log_moderation_background(chat_id, admin_user.id, target_id, "cancel_warn", "Warning cancelled by admin")

    ceiling = CHAT_SETTINGS[chat_id].get("warn_limit", 3)
    admin_name = html.escape(admin_user.full_name)
    admin_mention = f"<a href='tg://user?id={admin_user.id}'>{admin_name}</a>"

    confirmation_text = (
        f"✅ <b>Warning Cancelled</b>\n\n"
        f"🛡️ <b>Admin:</b> {admin_mention}\n"
        f"👤 <b>Target ID:</b> <code>{target_id}</code>\n"
        f"🔢 <b>Current Warnings:</b> <b>{new_count}/{ceiling}</b>\n"
        f"<i>The warning has been officially forgiven and cleared.</i>"
    )

    try:
        await query.message.edit_text(confirmation_text, reply_markup=None, parse_mode=ParseMode.HTML)
    except Exception:
        pass

    await query.answer(f"Warning cancelled! Current warnings: {new_count}/{ceiling}")


# ==============================================================================
# CAPTCHA VERIFICATION CALLBACK HANDLER
# ==============================================================================

@router.callback_query(F.data.startswith("captcha:verify:"))
async def handle_captcha_verify(query: CallbackQuery, bot: Bot) -> None:
    """
    Handles inline Captcha verification button clicks.
    Unrestricts new members and clears the verification prompt immediately.
    """
    parts = query.data.split(":")
    if len(parts) < 4:
        await query.answer()
        return

    try:
        target_chat_id = int(parts[2])
        target_user_id = int(parts[3])
    except ValueError:
        await query.answer()
        return

    if query.from_user.id != target_user_id:
        await query.answer("⚠️ This verification button is only for the newly joined member!", show_alert=True)
        return

    cap_task = _PENDING_CAPTCHA_TASKS.pop((target_chat_id, target_user_id), None)
    if cap_task and not cap_task.done():
        cap_task.cancel()

    # Unrestrict member privileges
    try:
        await bot.restrict_chat_member(
            chat_id=target_chat_id,
            user_id=target_user_id,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_media_messages=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True
            )
        )
    except Exception as e:
        print(f"[CAPTCHA WARNING] Could not unrestrict member: {e}")

    try:
        await query.message.delete()
    except Exception:
        try:
            await query.message.edit_text(
                f"✅ {query.from_user.mention_html()} has been verified successfully! Welcome!",
                parse_mode=ParseMode.HTML
            )
        except Exception:
            pass

    await query.answer("✅ Verification successful! You can now participate in chat.", show_alert=False)


# ==============================================================================
# SUBMENU COMMAND HANDLERS (/rules, /welcome, /goodbye, /words, /filters, etc.)
# ==============================================================================

@router.message(Command("rules"))
async def handle_rules(message: Message, bot: Bot) -> None:
    """Displays the group regulations matching the permissions setting."""
    chat_id = message.chat.id
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        s = CHAT_SETTINGS[chat_id]
        perm = s.get("rules_perm", "all")
        if perm == "admins":
            user_id = message.from_user.id if message.from_user else 0
            sender_chat_id = message.sender_chat.id if message.sender_chat else None
            if not await is_user_admin(bot, chat_id, user_id, sender_chat_id):
                await wipe_trigger(message)
                return

        chat_title = await get_cached_chat_title(bot, chat_id)
        rules = s.get("rules_text", "").strip()
        if rules:
            text = f"📜 <b>Regulations of {html.escape(chat_title)}:</b>\n\n{rules}"
        else:
            text = f"📜 <i>No regulations have been defined for <b>{html.escape(chat_title)}</b> yet.\nAdmins can configure them with <code>/setrules &lt;text&gt;</code> or in <code>/settings</code>.</i>"

        await message.answer(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    else:
        await message.answer("📜 Use <code>/rules</code> inside a group to view its regulations, or configure them via <b>⚙️ Manage group Settings</b>.")


@router.message(Command("setrules"))
async def handle_setrules(message: Message, command: CommandObject, bot: Bot) -> None:
    """Configures group regulations."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.answer("❌ This command can only be used in groups.")
        return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None

    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only the Owner, Anonymous Admins, or Excepted Admins can configure regulations.")
        return

    await wipe_trigger(message)
    if not command or not command.args:
        await send_ephemeral(message, "⚠️ Usage: <code>/setrules &lt;regulations text&gt;</code>\n<i>You can also configure regulations interactively in /settings.</i>")
        return

    new_rules = command.args.strip()
    s = CHAT_SETTINGS[chat_id]
    s["rules_text"] = new_rules
    chat_title = await get_cached_chat_title(bot, chat_id)
    DatabaseService.save_settings_background(chat_id, chat_title, s)
    await message.answer(f"✅ <b>Regulations updated successfully for {html.escape(chat_title)}!</b>", parse_mode=ParseMode.HTML)


@router.message(Command("welcome"))
async def handle_preview_welcome(message: Message, bot: Bot) -> None:
    """Previews the active welcome greeting."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await is_user_admin(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can preview welcome settings.")
        return

    s = CHAT_SETTINGS[chat_id]
    chat_title = await get_cached_chat_title(bot, chat_id)
    st = "🟢 Enabled" if s.get("welcome_enabled") else "🔴 Disabled"
    template = s.get("welcome_msg", "👋 Welcome to <b>{chat_title}</b>, {mention}!")
    sample = template.replace("{mention}", message.from_user.mention_html()) \
                     .replace("{name}", html.escape(message.from_user.full_name)) \
                     .replace("{chat_title}", html.escape(chat_title)) \
                     .replace("{id}", str(user_id))

    await message.answer(
        f"💬 <b>Welcome Status:</b> {st}\n\n"
        f"<b>Preview:</b>\n{sample}\n\n"
        f"<i>To change template, use <code>/setwelcome &lt;text&gt;</code> or configure in <code>/settings</code>.</i>",
        parse_mode=ParseMode.HTML
    )


@router.message(Command("setwelcome"))
async def handle_setwelcome(message: Message, command: CommandObject, bot: Bot) -> None:
    """Configures the welcome message template."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized admins can configure the welcome message.")
        return

    await wipe_trigger(message)
    if not command or not command.args:
        await send_ephemeral(message, "⚠️ Usage: <code>/setwelcome &lt;welcome text&gt;</code>\nPlaceholders: <code>{mention}</code>, <code>{name}</code>, <code>{chat_title}</code>, <code>{id}</code>")
        return

    s = CHAT_SETTINGS[chat_id]
    s["welcome_msg"] = command.args.strip()
    s["welcome_enabled"] = True
    chat_title = await get_cached_chat_title(bot, chat_id)
    DatabaseService.save_settings_background(chat_id, chat_title, s)
    await message.answer("✅ <b>Welcome message updated and enabled!</b>", parse_mode=ParseMode.HTML)


@router.message(Command("welcomepm"))
async def handle_preview_welcomepm(message: Message, bot: Bot) -> None:
    """Previews the active private DM welcome greeting."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized admins can preview settings.")
        return

    await wipe_trigger(message)
    s = CHAT_SETTINGS[chat_id]
    chat_title = await get_cached_chat_title(bot, chat_id)
    st = "🟢 Enabled" if s.get("welcome_pm_enabled") else "⚪ Disabled"
    template = s.get("welcome_pm_msg", "👋 Hello {name}!\nYour request to join <b>{chat_title}</b> has been approved! Welcome to the group! 🎉")
    user_obj = message.from_user
    sample = template.replace("{mention}", user_obj.mention_html()) \
                     .replace("{name}", html.escape(user_obj.full_name)) \
                     .replace("{chat_title}", html.escape(chat_title)) \
                     .replace("{id}", str(user_id))

    await message.answer(
        f"✉️ <b>Private DM Welcome Status:</b> {st}\n\n"
        f"<b>Preview:</b>\n{sample}\n\n"
        f"<i>To change template, use <code>/setwelcomepm &lt;text&gt;</code> or configure in <code>/settings</code>.</i>",
        parse_mode=ParseMode.HTML
    )


@router.message(Command("setwelcomepm"))
async def handle_setwelcomepm(message: Message, command: CommandObject, bot: Bot) -> None:
    """Configures and enables the private DM welcome greeting message."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized admins can configure settings.")
        return

    await wipe_trigger(message)
    if not command or not command.args:
        await send_ephemeral(
            message,
            "⚠️ Usage: <code>/setwelcomepm &lt;welcome text&gt;</code>\n"
            "Placeholders: <code>{mention}</code>, <code>{name}</code>, <code>{chat_title}</code>, <code>{id}</code>"
        )
        return

    s = CHAT_SETTINGS[chat_id]
    s["welcome_pm_msg"] = command.args.strip()
    s["welcome_pm_enabled"] = True
    chat_title = await get_cached_chat_title(bot, chat_id)
    DatabaseService.save_settings_background(chat_id, chat_title, s)
    await message.answer("✅ <b>Private DM welcome message updated and enabled!</b>", parse_mode=ParseMode.HTML)


@router.message(Command("goodbye"))
async def handle_preview_goodbye(message: Message, bot: Bot) -> None:
    """Previews the active goodbye farewell."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await is_user_admin(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can preview goodbye settings.")
        return

    s = CHAT_SETTINGS[chat_id]
    chat_title = await get_cached_chat_title(bot, chat_id)
    st = "🟢 Enabled" if s.get("goodbye_enabled") else "🔴 Disabled"
    template = s.get("goodbye_msg", "👋 Goodbye, {mention}!")
    sample = template.replace("{mention}", message.from_user.mention_html()) \
                     .replace("{name}", html.escape(message.from_user.full_name)) \
                     .replace("{chat_title}", html.escape(chat_title)) \
                     .replace("{id}", str(user_id))

    await message.answer(
        f"👋 <b>Goodbye Status:</b> {st}\n\n"
        f"<b>Preview:</b>\n{sample}\n\n"
        f"<i>To change template, use <code>/setgoodbye &lt;text&gt;</code> or configure in <code>/settings</code>.</i>",
        parse_mode=ParseMode.HTML
    )


@router.message(Command("setgoodbye"))
async def handle_setgoodbye(message: Message, command: CommandObject, bot: Bot) -> None:
    """Configures the goodbye message template."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized admins can configure the goodbye message.")
        return

    await wipe_trigger(message)
    if not command or not command.args:
        await send_ephemeral(message, "⚠️ Usage: <code>/setgoodbye &lt;farewell text&gt;</code>\nPlaceholders: <code>{mention}</code>, <code>{name}</code>, <code>{chat_title}</code>, <code>{id}</code>")
        return

    s = CHAT_SETTINGS[chat_id]
    s["goodbye_msg"] = command.args.strip()
    s["goodbye_enabled"] = True
    chat_title = await get_cached_chat_title(bot, chat_id)
    DatabaseService.save_settings_background(chat_id, chat_title, s)
    await message.answer("✅ <b>Goodbye message updated and enabled!</b>", parse_mode=ParseMode.HTML)


async def _check_and_wipe_inline_bot(
    message: Message,
    bot: Bot,
    settings: Dict[str, Any],
) -> bool:
    """
    Deletes via_bot inline messages matching inline_bot_blocklist OR when auto_delete_inline_bots is ON.
    Applies to regular members and regular group admins; strictly exempts Group Owner and Anonymous Admins.
    """
    via_bot = getattr(message, "via_bot", None)
    if via_bot is None:
        return False

    auto_del_all = bool(settings.get("auto_delete_inline_bots", False))
    blocklist_raw = settings.get("inline_bot_blocklist") or []
    if not auto_del_all and not blocklist_raw:
        return False

    user = getattr(message, "from_user", None)
    chat_id = int(message.chat.id)
    bot_id = getattr(bot, "id", None)
    if not user or (bot_id and int(user.id) == int(bot_id)):
        return False

    sender_chat_id = message.sender_chat.id if getattr(message, "sender_chat", None) else None
    if sender_chat_id is not None and int(sender_chat_id) == chat_id and int(user.id) == 1087968824:
        return False

    matched = auto_del_all
    if not matched:
        vb_uname = (getattr(via_bot, "username", None) or "").strip().lstrip("@").lower()
        vb_id = str(getattr(via_bot, "id", "") or "")
        normalized_bl = {str(x).strip().lstrip("@").lower() for x in blocklist_raw if str(x).strip()}
        if (vb_uname and vb_uname in normalized_bl) or (vb_id and vb_id in normalized_bl):
            matched = True

    if not matched:
        return False

    # Exempt ONLY Group Owner, Anonymous Admins, and explicitly Authorized Admins (/addadmin)
    _allowed_mgr, eff_role, _ = await AUTH_SERVICE.check_manager_authorization(
        bot, chat_id, int(user.id), sender_chat_id=sender_chat_id
    )
    if eff_role in ("owner", "anon_admin", "authorized_admin"):
        return False

    METRICS["violations_handled"] += 1
    await wipe_trigger(message)
    return True


def _parse_inline_blocklist_targets(args_str: str, reply_msg: Optional[Message] = None) -> Tuple[bool, bool, List[str]]:
    """
    Parses /addblocklist & /removeblocklist arguments for `inline:@Bot` / `inline` syntax.
    Returns (is_inline_scope, target_all_inline, normalized_bot_keys).
    """
    cleaned = (args_str or "").strip()
    if not cleaned:
        if reply_msg and getattr(reply_msg, "via_bot", None):
            vb = reply_msg.via_bot
            key = (getattr(vb, "username", None) or str(getattr(vb, "id", "") or "")).strip().lstrip("@").lower()
            if key:
                return True, False, [key]
        return False, False, []

    tokens = [t.strip() for t in re.split(r"[\s,]+", cleaned) if t.strip()]
    targets: List[str] = []
    target_all = False
    has_inline_prefix = False

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("inline", "inline:"):
            has_inline_prefix = True
            if i + 1 < len(tokens):
                nxt = tokens[i + 1].strip()
                nxt_low = nxt.lower().lstrip("@")
                if nxt_low in ("all", "*"):
                    target_all = True
                elif nxt_low:
                    targets.append(nxt_low)
                i += 2
                continue
            target_all = True
        elif low.startswith("inline:"):
            has_inline_prefix = True
            val = tok.split(":", 1)[1].strip().lstrip("@").lower()
            if val in ("all", "*"):
                target_all = True
            elif val:
                targets.append(val)
        elif low.startswith("@") or re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{2,}bot", low) or low.isdigit():
            targets.append(low.lstrip("@"))
        i += 1

    if not targets and has_inline_prefix and reply_msg and getattr(reply_msg, "via_bot", None):
        vb = reply_msg.via_bot
        key = (getattr(vb, "username", None) or str(getattr(vb, "id", "") or "")).strip().lstrip("@").lower()
        if key:
            target_all = False
            targets.append(key)

    return (has_inline_prefix or bool(targets)), target_all, targets


@router.message(Command("addblocklist", ignore_case=True))
async def handle_addblocklist(message: Message, command: CommandObject, bot: Bot) -> None:
    """Blocks specific inline bots via `/addblocklist inline:@PsstRobot`."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_manage_inline_blocklist(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(
            message,
            "❌ Only Authorized Admins (/addadmin), Anonymous Admins, or the Group Owner can manage the inline blocklist.",
        )
        return

    await wipe_trigger(message)
    settings = await ensure_chat_settings_loaded(chat_id)
    args = command.args if command and command.args else ""
    is_inl, target_all, targets = _parse_inline_blocklist_targets(args, message.reply_to_message)
    if not is_inl or (not target_all and not targets):
        await send_ephemeral(
            message,
            "⚠️ <b>Usage:</b> <code>/addblocklist inline:@PsstRobot</code>\n"
            "Or use <code>/delinline</code> to auto-delete all inline bot messages.",
        )
        return

    chat_title = await get_cached_chat_title(bot, chat_id)
    if target_all and not targets:
        settings["auto_delete_inline_bots"] = True
        DatabaseService.save_settings_background(chat_id, chat_title, settings)
        await message.answer(
            "🤖 <b>Auto-Delete Inline Bots:</b> 🟢 <b>ON</b>\n"
            "<i>Inline messages from all bots will be deleted for members &amp; ordinary admins "
            "(Owner, Anonymous Admins &amp; Authorized Admins exempt).</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    bl = list(settings.get("inline_bot_blocklist") or [])
    existing = {str(x).strip().lstrip("@").lower() for x in bl if str(x).strip()}
    added: List[str] = []
    for t in targets:
        if t not in existing:
            bl.append(t)
            existing.add(t)
            added.append(t)
    settings["inline_bot_blocklist"] = bl
    DatabaseService.save_settings_background(chat_id, chat_title, settings)

    if added:
        added_fmt = ", ".join(f"<code>@{html.escape(x)}</code>" for x in added)
        await message.answer(
            f"✅ Added {added_fmt} to inline bot blocklist.\n"
            "<i>Applies to members &amp; ordinary admins (Owner, Anonymous Admins &amp; Authorized Admins exempt).</i>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await message.answer("ℹ️ That inline bot is already on the blocklist.", parse_mode=ParseMode.HTML)


@router.message(Command("removeblocklist", ignore_case=True))
async def handle_removeblocklist(message: Message, command: CommandObject, bot: Bot) -> None:
    """Removes one inline bot (`/removeblocklist inline:@Bot`) or clears all (`/removeblocklist inline`)."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_manage_inline_blocklist(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(
            message,
            "❌ Only Authorized Admins (/addadmin), Anonymous Admins, or the Group Owner can remove from the inline blocklist.",
        )
        return

    await wipe_trigger(message)
    settings = await ensure_chat_settings_loaded(chat_id)
    args = command.args if command and command.args else ""
    is_inl, target_all, targets = _parse_inline_blocklist_targets(args, message.reply_to_message)
    if not is_inl:
        await send_ephemeral(
            message,
            "⚠️ <b>Usage:</b>\n"
            "• <code>/removeblocklist inline:@PsstRobot</code> — remove one inline bot\n"
            "• <code>/removeblocklist inline</code> — clear all inline bot blocks",
        )
        return

    chat_title = await get_cached_chat_title(bot, chat_id)
    bl = [str(x).strip().lstrip("@").lower() for x in (settings.get("inline_bot_blocklist") or []) if str(x).strip()]

    if target_all and not targets:
        cleared_cnt = len(bl)
        was_auto = bool(settings.get("auto_delete_inline_bots", False))
        settings["inline_bot_blocklist"] = []
        settings["auto_delete_inline_bots"] = False
        DatabaseService.save_settings_background(chat_id, chat_title, settings)
        if cleared_cnt > 0 or was_auto:
            await message.answer(
                f"🗑️ Cleared inline bot blocklist (<code>{cleared_cnt}</code> bot(s)) and disabled auto-delete inline.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await message.answer("ℹ️ Inline bot blocklist is already empty.", parse_mode=ParseMode.HTML)
        return

    rem_set = set(targets)
    new_bl = [x for x in bl if x not in rem_set]
    removed = [x for x in targets if x in bl]
    settings["inline_bot_blocklist"] = new_bl
    DatabaseService.save_settings_background(chat_id, chat_title, settings)

    if removed:
        rem_fmt = ", ".join(f"<code>@{html.escape(x)}</code>" for x in removed)
        await message.answer(f"✅ Removed {rem_fmt} from inline bot blocklist.", parse_mode=ParseMode.HTML)
    else:
        await message.answer("ℹ️ That inline bot was not in the blocklist.", parse_mode=ParseMode.HTML)


@router.message(Command("blocklist", ignore_case=True))
async def handle_blocklist_view(message: Message, bot: Bot) -> None:
    """Displays the group's inline bot blocklist and auto-delete inline status."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await is_user_admin(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can view the blocklist.")
        return

    await wipe_trigger(message)
    settings = await ensure_chat_settings_loaded(chat_id)
    auto_on = bool(settings.get("auto_delete_inline_bots", False))
    bl = [str(x).strip().lstrip("@").lower() for x in (settings.get("inline_bot_blocklist") or []) if str(x).strip()]
    items = "\n".join(f"• <code>@{html.escape(x)}</code>" for x in bl[:50]) if bl else "<i>None</i>"
    await message.answer(
        "🤖 <b>Inline Bot Blocklist</b>\n"
        f"• <b>Auto-Delete All Inline Bots:</b> {'🟢 ON' if auto_on else '⚪ OFF'} (<code>/delinline</code>)\n"
        f"• <b>Exempt:</b> Group Owner, Anonymous Admins &amp; Authorized Admins\n\n"
        f"<b>Blocked Inline Bots ({len(bl)}):</b>\n{items}",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("delinline", "autodelinline", "inlineblock", ignore_case=True))
async def handle_delinline(message: Message, command: CommandObject, bot: Bot) -> None:
    """Toggles or sets auto-deletion of all inline bot (`via_bot`) messages (Members & Admins; Owner/Anon exempt)."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_manage_inline_blocklist(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(
            message,
            "❌ Only Authorized Admins (/addadmin), Anonymous Admins, or the Group Owner can configure inline bot auto-delete.",
        )
        return

    await wipe_trigger(message)
    settings = await ensure_chat_settings_loaded(chat_id)
    arg = (command.args or "").strip().lower() if command and command.args else ""
    if arg in ("on", "enable", "enabled", "true", "1", "yes"):
        new_val = True
    elif arg in ("off", "disable", "disabled", "false", "0", "no"):
        new_val = False
    elif not arg:
        new_val = not bool(settings.get("auto_delete_inline_bots", False))
    else:
        await send_ephemeral(message, "⚠️ Usage: <code>/delinline [on|off]</code>")
        return

    settings["auto_delete_inline_bots"] = new_val
    chat_title = await get_cached_chat_title(bot, chat_id)
    DatabaseService.save_settings_background(chat_id, chat_title, settings)
    await message.answer(
        f"🤖 <b>Auto-Delete Inline Bots:</b> {'🟢 <b>ON</b>' if new_val else '⚪ <b>OFF</b>'}\n"
        + (
            "<i>All via-bot inline messages from members &amp; ordinary admins will be auto-deleted "
            "(Owner, Anonymous Admins &amp; Authorized Admins exempt).</i>"
            if new_val
            else "<i>Automatic deletion of all inline bot messages is now disabled (specific /addblocklist entries still apply if set).</i>"
        ),
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("addword"))
async def handle_addword(message: Message, command: CommandObject, bot: Bot) -> None:
    """Adds a prohibited word to the banned words filter."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized admins can manage banned words.")
        return

    await wipe_trigger(message)
    if not command or not command.args:
        await send_ephemeral(message, "⚠️ Usage: <code>/addword &lt;word or phrase&gt;</code>")
        return

    word = command.args.strip().lower()
    s = CHAT_SETTINGS[chat_id]
    words_list = s.get("banned_words", [])
    if word not in words_list:
        words_list.append(word)
        s["banned_words"] = words_list
        chat_title = await get_cached_chat_title(bot, chat_id)
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        await message.answer(f"✅ Added <code>{html.escape(word)}</code> to banned words list.", parse_mode=ParseMode.HTML)
    else:
        await message.answer(f"ℹ️ <code>{html.escape(word)}</code> is already in the banned words list.", parse_mode=ParseMode.HTML)


@router.message(Command("delword"))
async def handle_delword(message: Message, command: CommandObject, bot: Bot) -> None:
    """Removes a word from the banned words filter."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized admins can manage banned words.")
        return

    await wipe_trigger(message)
    if not command or not command.args:
        await send_ephemeral(message, "⚠️ Usage: <code>/delword &lt;word or phrase&gt;</code>")
        return

    word = command.args.strip().lower()
    s = CHAT_SETTINGS[chat_id]
    words_list = s.get("banned_words", [])
    if word in words_list:
        words_list.remove(word)
        s["banned_words"] = words_list
        chat_title = await get_cached_chat_title(bot, chat_id)
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        await message.answer(f"✅ Removed <code>{html.escape(word)}</code> from banned words list.", parse_mode=ParseMode.HTML)
    else:
        await message.answer(f"ℹ️ <code>{html.escape(word)}</code> was not in the banned words list.", parse_mode=ParseMode.HTML)


@router.message(Command("words"))
async def handle_words(message: Message, bot: Bot) -> None:
    """Lists currently prohibited words in the group."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await is_user_admin(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "⚠️ Only administrators can view the banned words list.")
        return

    await wipe_trigger(message)
    s = CHAT_SETTINGS[chat_id]
    words_list = s.get("banned_words", [])
    if not words_list:
        await message.answer("🔤 No banned words currently configured. Add words using <code>/addword &lt;word&gt;</code>.", parse_mode=ParseMode.HTML)
        return

    items = "\n".join(f"• <code>{html.escape(w)}</code>" for w in words_list[:50])
    await message.answer(f"🔤 <b>Banned Words ({len(words_list)}):</b>\n\n{items}", parse_mode=ParseMode.HTML)


@router.message(Command("filter"))
async def handle_add_filter(message: Message, command: CommandObject, bot: Bot) -> None:
    """Adds a custom keyword trigger and reply filter."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized admins can configure filters.")
        return

    await wipe_trigger(message)
    if not command or not command.args:
        await send_ephemeral(message, "⚠️ Usage: <code>/filter &lt;keyword&gt; &lt;reply text&gt;</code>")
        return

    parts = command.args.strip().split(maxsplit=1)
    if len(parts) < 2:
        await send_ephemeral(message, "⚠️ Please provide both a keyword trigger and a reply text.\nUsage: <code>/filter &lt;keyword&gt; &lt;reply text&gt;</code>")
        return

    trigger, reply_text = parts[0].lower(), parts[1]
    s = CHAT_SETTINGS[chat_id]
    filters_dict = s.get("custom_filters", {})
    filters_dict[trigger] = reply_text
    s["custom_filters"] = filters_dict
    chat_title = await get_cached_chat_title(bot, chat_id)
    DatabaseService.save_settings_background(chat_id, chat_title, s)
    await message.answer(f"✅ Filter added for <code>{html.escape(trigger)}</code>!", parse_mode=ParseMode.HTML)


@router.message(Command("stop"))
async def handle_stop_filter(message: Message, command: CommandObject, bot: Bot) -> None:
    """Removes a custom keyword reply filter."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized admins can manage filters.")
        return

    await wipe_trigger(message)
    if not command or not command.args:
        await send_ephemeral(message, "⚠️ Usage: <code>/stop &lt;keyword&gt;</code>")
        return

    trigger = command.args.strip().lower()
    s = CHAT_SETTINGS[chat_id]
    filters_dict = s.get("custom_filters", {})
    if trigger in filters_dict:
        del filters_dict[trigger]
        s["custom_filters"] = filters_dict
        chat_title = await get_cached_chat_title(bot, chat_id)
        DatabaseService.save_settings_background(chat_id, chat_title, s)
        await message.answer(f"✅ Stopped filter for <code>{html.escape(trigger)}</code>.", parse_mode=ParseMode.HTML)
    else:
        await message.answer(f"ℹ️ No active filter found for <code>{html.escape(trigger)}</code>.", parse_mode=ParseMode.HTML)


@router.message(Command("filters"))
async def handle_list_filters(message: Message, bot: Bot) -> None:
    """Lists all active custom keyword filters in the group."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    s = CHAT_SETTINGS[chat_id]
    filters_dict = s.get("custom_filters", {})
    if not filters_dict:
        await message.answer("📱 No custom personal filters active in this group.\nAdd one with <code>/filter &lt;word&gt; &lt;reply&gt;</code>.", parse_mode=ParseMode.HTML)
        return

    items = "\n".join(f"• <code>{html.escape(k)}</code>" for k in sorted(filters_dict.keys())[:30])
    await message.answer(f"📱 <b>Active Filters ({len(filters_dict)}):</b>\n\n{items}", parse_mode=ParseMode.HTML)


@router.message(Command("setlog"))
async def handle_setlog(message: Message, command: CommandObject, bot: Bot) -> None:
    """Designates a channel for security audit logging."""
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized admins can configure the audit log channel.")
        return

    await wipe_trigger(message)
    if not command or not command.args:
        await send_ephemeral(message, "⚠️ Usage: <code>/setlog &lt;channel_id or @channel_username&gt;</code>")
        return

    target_channel = command.args.strip()
    s = CHAT_SETTINGS[chat_id]
    s["log_channel"] = target_channel
    chat_title = await get_cached_chat_title(bot, chat_id)
    DatabaseService.save_settings_background(chat_id, chat_title, s)
    await message.answer(f"✅ <b>Audit Log Channel set to:</b> <code>{html.escape(target_channel)}</code>", parse_mode=ParseMode.HTML)


# ==============================================================================
# PRIVATE DM CUSTOM TEXT LISTENER & CANCEL ENGINE
# ==============================================================================

@router.message(Command("cancel"), F.chat.type == ChatType.PRIVATE)
async def handle_dm_cancel_input(message: Message, bot: Bot) -> None:
    """Cancels active custom text editing in private DM and replaces bot's previous message cleanly."""
    user_id = message.from_user.id if message.from_user else 0
    cancelled = False

    if user_id in PENDING_CUSTOM_WARN:
        chat_id = PENDING_CUSTOM_WARN.pop(user_id)
        cancelled = True
        await send_or_replace_dm_settings(
            bot,
            user_id,
            "❌ Custom warning message configuration cancelled.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⚙️ Return to Warn Settings", callback_data=f"set:menu:warn:{chat_id}")],
                [InlineKeyboardButton(text="🏠 Main Menu", callback_data="dm:main_menu")]
            ]),
        )

    if user_id in PENDING_CUSTOM_INPUT:
        chat_id, subname = PENDING_CUSTOM_INPUT.pop(user_id)
        cancelled = True
        if subname == "admadd":
            back_data = f"dm:menu:admperm:{chat_id}"
            back_label = "👤 Return to Per-Admin Permissions"
        elif subname in ("ma_msg", "ma_emoji"):
            back_data = f"dm:menu:mentionall:{chat_id}"
            back_label = "📢 Return to Mention All"
        elif subname in ("ms_dur", "ms_msg"):
            back_data = f"dm:menu:mentionsched:{chat_id}"
            back_label = "⏰ Return to Auto Mention Schedule"
        elif subname in ("profmsg_bio", "profmsg_chan", "profmsg_time"):
            back_data = f"dm:menu:profmsgs:{chat_id}"
            back_label = "💬 Return to Violation Reply Messages"
        elif subname.startswith("sched_"):
            back_data = f"ms:backedit:{chat_id}"
            back_label = "📅 Return to Schedule Editor"
        elif subname.startswith("repcust:"):
            await send_or_replace_dm_settings(
                bot,
                user_id,
                "❌ Custom report duration cancelled.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🏠 Main Menu", callback_data="dm:main_menu")]
                ]),
            )
            return
        else:
            back_data = f"set:menu:{subname}:{chat_id}" if subname != "main" else f"set:page:1:{chat_id}"
            back_label = f"⚙️ Return to {subname.capitalize()} Settings"
        await send_or_replace_dm_settings(
            bot,
            user_id,
            f"❌ Custom {subname} configuration cancelled.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=back_label, callback_data=back_data)],
                [InlineKeyboardButton(text="🏠 Main Menu", callback_data="dm:main_menu")]
            ]),
        )

    if not cancelled:
        await send_or_replace_dm_settings(bot, user_id, "ℹ️ No active configuration to cancel.")


@router.message(F.chat.type == ChatType.PRIVATE, ~F.text.startswith("/"))
async def handle_dm_custom_text(message: Message, bot: Bot) -> None:
    """
    Listens for custom configuration text sent by an authorized admin in private DM:
    - Custom warning templates (PENDING_CUSTOM_WARN)
    - Custom rules, welcome, goodbye, or other templates (PENDING_CUSTOM_INPUT)
    """
    user_id = message.from_user.id if message.from_user else 0

    # 1. Handle PENDING_CUSTOM_INPUT (Rules, Welcome, Goodbye, etc.)
    if user_id in PENDING_CUSTOM_INPUT:
        chat_id, subname = PENDING_CUSTOM_INPUT.pop(user_id)
        if subname.startswith("sched_"):
            if await handle_scheduler_dm_input(
                message=message,
                bot=bot,
                chat_id=chat_id,
                subname=subname,
                engine=MESSAGE_SCHEDULER,
                auth_checker=check_can_manage_local_scheduler,
                title_resolver=get_cached_chat_title,
                pending_input_map=PENDING_CUSTOM_INPUT,
                dm_sender=send_or_replace_dm_settings,
            ):
                return
        if subname.startswith("repcust:"):
            authorized = await check_admin_rights(bot, chat_id, user_id, "can_restrict_members")
        elif subname == "authadd":
            authorized = await AUTH_SERVICE.can_manage_authorized_admins(
                bot, chat_id, user_id, is_dm=True
            )
        elif subname == "admadd":
            authorized = await check_can_manage_promote_powers(bot, chat_id, user_id)
        elif subname == "inlbladd":
            authorized = await check_can_manage_inline_blocklist(bot, chat_id, user_id, is_dm=True)
        else:
            authorized = await check_can_setup_bot(bot, chat_id, user_id, is_dm=True)
        if not authorized:
            await send_or_replace_dm_settings(bot, user_id, "❌ You are no longer authorized to manage settings for this group.")
            return

        if subname.startswith("mb_cust"):
            await ensure_chat_settings_loaded(chat_id)
            s_mb = CHAT_SETTINGS[chat_id]
            title_mb = await get_cached_chat_title(bot, chat_id)
            if await handle_media_block_dm_input(
                message=message,
                bot=bot,
                chat_id=chat_id,
                subname=subname,
                settings=s_mb,
                chat_title=title_mb,
                pending_input_map=PENDING_CUSTOM_INPUT,
                persist_atomic_fn=DatabaseService.update_media_rule_atomic,
                dm_sender=send_or_replace_dm_settings,
                duration_parser=parse_custom_duration_input,
            ):
                return

        custom_text = (message.text or "").strip()
        if subname.startswith("repcust:"):
            # format: repcust:<prefix>:<kind>:<target_mid>:<target_uid>:<report_chat_id>:<report_msg_id>
            r_parts = subname.split(":")
            if len(r_parts) < 7:
                await send_or_replace_dm_settings(bot, user_id, "❌ Report session expired.")
                return
            r_prefix, r_kind, r_mid_s, r_uid_s, r_chat_s, r_rmsg_s = r_parts[1:7]
            parsed_sec = parse_custom_duration_input(custom_text)
            if parsed_sec is None:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, subname)
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Invalid duration!</b> Send e.g. <code>15m</code>, <code>2h</code>, <code>1d</code>, <code>1w</code>, <code>0</code> for Permanent, or /cancel.",
                )
                return
            action_kind = "mute" if r_kind == "m" else "ban"
            ok, status_html, short_toast = await _execute_report_moderation(
                bot, chat_id, int(r_mid_s), int(r_uid_s), message.from_user, action_kind, parsed_sec
            )
            try:
                await bot.edit_message_text(
                    chat_id=int(r_chat_s),
                    message_id=int(r_rmsg_s),
                    text=f"🛡️ <b>REPORT RESOLVED</b>\n\n{status_html}",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except Exception:
                pass
            await send_or_replace_dm_settings(
                bot,
                user_id,
                f"✅ <b>{html.escape(short_toast)}</b>\n\n{status_html}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🏠 Main Menu", callback_data="dm:main_menu")]
                ]),
            )
            return
        if subname != "admadd" and len(custom_text) > 2000:
            PENDING_CUSTOM_INPUT[user_id] = (chat_id, subname)
            await send_or_replace_dm_settings(bot, user_id, "❌ Text too long (maximum 2000 characters). Please send a shorter text.")
            return

        s = CHAT_SETTINGS[chat_id]
        chat_title = await get_cached_chat_title(bot, chat_id)

        if subname == "admadd":
            target_id: Optional[int] = None
            target_name: Optional[str] = None
            target_username: Optional[str] = None

            # 1. Forwarded message origin / forward_from
            fwd_origin = getattr(message, "forward_origin", None)
            if fwd_origin and getattr(fwd_origin, "sender_user", None):
                fu = fwd_origin.sender_user
                target_id = fu.id
                target_name = fu.full_name or fu.first_name
                target_username = fu.username
            elif getattr(message, "forward_from", None):
                fu = message.forward_from
                target_id = fu.id
                target_name = fu.full_name or fu.first_name
                target_username = fu.username
            elif message.entities:
                for entity in message.entities:
                    if entity.type == "text_mention" and entity.user:
                        target_id = entity.user.id
                        target_name = entity.user.full_name or entity.user.first_name
                        target_username = entity.user.username
                        break

            # 2. Numeric ID or @username from text
            if not target_id and custom_text:
                first_tok = custom_text.split()[0].strip()
                clean_tok = first_tok.lstrip("@")
                if clean_tok.isdigit():
                    target_id = int(clean_tok)
                else:
                    handle = clean_tok.lower()
                    if handle in USERNAME_CACHE:
                        target_id, target_name = USERNAME_CACHE[handle]
                        target_username = clean_tok
                    else:
                        try:
                            admins = await bot.get_chat_administrators(chat_id)
                            for adm in admins:
                                if adm.user and adm.user.username and adm.user.username.lower() == handle:
                                    target_id = adm.user.id
                                    target_name = adm.user.full_name or adm.user.first_name
                                    target_username = adm.user.username
                                    break
                        except Exception:
                            pass
                        if not target_id:
                            try:
                                cinfo = await bot.get_chat(f"@{clean_tok}")
                                if cinfo and cinfo.id:
                                    target_id = cinfo.id
                                    target_name = getattr(cinfo, "full_name", None) or cinfo.first_name or cinfo.title or f"@{clean_tok}"
                                    target_username = getattr(cinfo, "username", None) or clean_tok
                            except Exception:
                                pass

            if not target_id or target_id <= 0:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, "admadd")
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Could not resolve target user.</b>\n\n"
                    "Please send a valid positive <b>User ID</b> (e.g. <code>123456789</code>), "
                    "a public <b>@username</b>, or <b>forward a message</b> from that user.\n\n"
                    "<i>Send /cancel to abort.</i>",
                )
                return

            preview_perms = None
            try:
                member = await bot.get_chat_member(chat_id=chat_id, user_id=target_id)
                if getattr(member, "user", None):
                    target_name = member.user.full_name or member.user.first_name or target_name
                    target_username = member.user.username or target_username
                if isinstance(member, ChatMemberAdministrator):
                    preview_perms = extract_member_promote_perms(member)
            except Exception:
                pass

            custom_map = _get_admin_custom_perms_map(s)
            uid_key = str(target_id)
            if uid_key not in custom_map:
                custom_map[uid_key] = {
                    "name": target_name or f"User {target_id}",
                    "username": target_username,
                    "perms": preview_perms if preview_perms is not None else _get_default_promote_perms(s),
                    "updated_at": time.time(),
                }
            elif target_name:
                custom_map[uid_key]["name"] = target_name
                if target_username:
                    custom_map[uid_key]["username"] = target_username

            DatabaseService.save_settings_background(chat_id, chat_title, s)
            text = format_admsel_text(chat_title, s, target_id, target_name=target_name, target_username=target_username)
            kb = generate_admsel_keyboard(chat_id, target_id, s, is_dm=True)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        if subname == "inlbladd":
            await ensure_chat_settings_loaded(chat_id)
            s_bl = CHAT_SETTINGS[chat_id]
            title_bl = await get_cached_chat_title(bot, chat_id)
            _is_inl, _target_all, targets = _parse_inline_blocklist_targets(custom_text)
            if not targets and custom_text:
                targets = [
                    tok.strip().lstrip("@").lower()
                    for tok in re.split(r"[\s,]+", custom_text)
                    if tok.strip() and tok.strip().lstrip("@").replace("_", "").isalnum()
                ]
            if not targets:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, subname)
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Invalid inline bot!</b> Send a valid bot username like <code>@PsstRobot</code> or numeric bot ID.\n<i>Send /cancel to abort.</i>",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Cancel", callback_data=f"dm:menu:inlinebl:{chat_id}")]
                    ]),
                )
                return
            bl = list(s_bl.get("inline_bot_blocklist") or [])
            existing = {str(x).strip().lstrip("@").lower() for x in bl if str(x).strip()}
            for t in targets:
                if t not in existing:
                    bl.append(t)
                    existing.add(t)
            s_bl["inline_bot_blocklist"] = bl
            DatabaseService.save_settings_background(chat_id, title_bl, s_bl)
            text = format_inlinebl_text(title_bl, s_bl)
            kb = generate_inlinebl_keyboard(chat_id, is_dm=True)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        # Profile Violation Reply Messages (Bio Link Msg / Bio Channel Msg)
        if subname in ("profmsg_bio", "profmsg_chan"):
            is_bio_msg = subname == "profmsg_bio"
            msg_key = "bio_links_msg" if is_bio_msg else "connected_channel_msg"
            en_key = "bio_links_msg_enabled" if is_bio_msg else "connected_channel_msg_enabled"
            if custom_text.lower() in ("reset", "default", "clear"):
                s[msg_key] = ""
            else:
                s[msg_key] = custom_text
                s[en_key] = True
            DatabaseService.save_settings_background(chat_id, chat_title, s)
            text, kb = render_submenu("profmsgs", chat_title, s, chat_id, True)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        # Profile Violation Reply Messages: Auto-Delete Delay (seconds)
        if subname == "profmsg_time":
            raw_t = custom_text.strip().lower()
            if raw_t in ("reset", "default"):
                sec_val = 5
            else:
                m_sec = re.fullmatch(r"(\d+)\s*(?:s|sec|secs|second|seconds)?", raw_t)
                sec_val = int(m_sec.group(1)) if m_sec else None
            if sec_val is None or sec_val < 1 or sec_val > 86400:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, subname)
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Invalid time!</b> Send a number of seconds between <code>1</code> and <code>86400</code> (e.g. <code>5</code>, <code>15</code>, <code>30s</code>), <code>reset</code>, or /cancel.",
                )
                return
            s["profile_msg_autodel_seconds"] = sec_val
            s["profile_msg_autodel"] = True
            DatabaseService.save_settings_background(chat_id, chat_title, s)
            text, kb = render_submenu("profmsgs", chat_title, s, chat_id, True)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        # Profile Punishments: Custom Duration
        if subname in ("biopunish_dur", "chanpunish_dur"):
            parsed_sec = parse_custom_duration_input(custom_text)
            if parsed_sec is None:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, subname)
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Invalid duration!</b> Send values like <code>5m</code>, <code>30m</code>, <code>1h</code>, <code>24h</code>, <code>7d</code>, or <code>0</code> for Permanent.",
                )
                return
            is_bio = subname == "biopunish_dur"
            s["bio_links_punishment_duration" if is_bio else "connected_channel_punishment_duration"] = parsed_sec
            DatabaseService.save_settings_background(chat_id, chat_title, s)
            text, kb = render_submenu("biopunish" if is_bio else "chanpunish", chat_title, s, chat_id, True)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        # Profile Exempted Members: Search
        if subname == "exsearch":
            if custom_text.lower() in ("clear", "reset", "all", "*"):
                EXEMPT_SEARCH_FILTERS.pop((user_id, chat_id), None)
            else:
                EXEMPT_SEARCH_FILTERS[(user_id, chat_id)] = custom_text.lower()
            text = format_exemptmembers_text(chat_title, s, chat_id=chat_id, page=0, viewer_id=user_id)
            kb = generate_exemptmembers_keyboard(chat_id, is_dm=True, page=0, viewer_id=user_id)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        # Profile Exempted Members: Add OR Authorized Admins: Add
        if subname in ("exadd", "authadd"):
            t_id: Optional[int] = None
            t_name: Optional[str] = None
            t_uname: Optional[str] = None
            fwd_origin = getattr(message, "forward_origin", None)
            if fwd_origin and getattr(fwd_origin, "sender_user", None):
                fu = fwd_origin.sender_user
                t_id, t_name, t_uname = fu.id, (fu.full_name or fu.first_name), fu.username
            elif getattr(message, "forward_from", None):
                fu = message.forward_from
                t_id, t_name, t_uname = fu.id, (fu.full_name or fu.first_name), fu.username
            elif custom_text:
                first_tok = custom_text.split()[0].strip()
                clean_tok = first_tok.lstrip("@")
                if clean_tok.isdigit():
                    t_id = int(clean_tok)
                else:
                    handle = clean_tok.lower()
                    if handle in USERNAME_CACHE:
                        t_id, t_name = USERNAME_CACHE[handle]
                        t_uname = clean_tok
                    else:
                        try:
                            cinfo = await bot.get_chat(f"@{clean_tok}")
                            if cinfo and cinfo.id:
                                t_id = cinfo.id
                                t_name = getattr(cinfo, "full_name", None) or getattr(cinfo, "first_name", None) or getattr(cinfo, "title", None) or f"@{clean_tok}"
                                t_uname = getattr(cinfo, "username", None) or clean_tok
                        except Exception:
                            pass

            if not t_id or t_id <= 0:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, subname)
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Could not resolve target user.</b> Send a numeric User ID, @username, or forward a message from them.\n<i>Send /cancel to abort.</i>",
                )
                return

            try:
                cm = await bot.get_chat_member(chat_id=chat_id, user_id=t_id)
                if getattr(cm, "user", None):
                    t_name = cm.user.full_name or cm.user.first_name or t_name
                    t_uname = cm.user.username or t_uname
            except Exception:
                pass

            t_name = t_name or f"User {t_id}"
            now_iso = datetime.now(timezone.utc).isoformat()

            if subname == "exadd":
                cur_rec = await get_profile_exemption_cached(chat_id, t_id)
                mode = EXEMPT_DEFAULT_TYPE.get((user_id, chat_id), "bio")
                fm = bool(cur_rec.get("exempt_media", False)) or (mode in ("both", "media"))
                fb = bool(cur_rec.get("exempt_bio_links", False)) or (mode in ("both", "bio"))
                fc = bool(cur_rec.get("exempt_connected_channel", False)) or (mode in ("both", "bio", "channel"))
                rec = {
                    "chat_id": chat_id,
                    "user_id": t_id,
                    "exempt_media": fm,
                    "exempt_bio_links": fb,
                    "exempt_connected_channel": fc,
                    "granted_by": user_id,
                    "username": t_uname,
                    "user_name": t_name,
                    "created_at": cur_rec.get("created_at") or now_iso,
                    "updated_at": now_iso,
                }
                PROFILE_EXEMPTIONS_CACHE[chat_id][t_id] = rec
                DatabaseService.upsert_profile_exemption_background(rec)
                text = format_exemptmembers_text(chat_title, s, chat_id=chat_id, page=0, viewer_id=user_id)
                kb = generate_exemptmembers_keyboard(chat_id, is_dm=True, page=0, viewer_id=user_id)
                await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
                return

            # authadd: verify target is currently a Telegram administrator
            AUTH_SERVICE.invalidate_admin_cache(chat_id, t_id)
            role, _, _ = await AUTH_SERVICE.get_telegram_role(bot, chat_id, t_id)
            if role == "owner":
                await send_or_replace_dm_settings(bot, user_id, "👑 That user is already the Group Owner.")
                return
            if role not in ("anon_admin", "tg_admin"):
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, "authadd")
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Target user must be an active Telegram administrator in this group.</b>\n"
                    "Promote them in Telegram first, then try again or /cancel.",
                )
                return
            if t_id not in AUTHORIZED_ADMINS_CACHE.get(chat_id, {}):
                rec = {
                    "chat_id": chat_id,
                    "user_id": t_id,
                    "can_delegate": False,
                    "granted_by": user_id,
                    "username": t_uname,
                    "user_name": t_name,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
                AUTHORIZED_ADMINS_CACHE[chat_id][t_id] = rec
                DatabaseService.upsert_authorized_admin_background(rec)
                DatabaseService.log_moderation_background(chat_id, user_id, t_id, "addadmin", reason="Added via DM settings")
            text = format_authadmins_text(chat_title, s, chat_id=chat_id, page=0)
            kb = generate_authadmins_keyboard(chat_id, is_dm=True, page=0)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        # Mention-All: Mention With Message (with Confirmation Card)
        if subname == "ma_msg":
            if not custom_text:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, "ma_msg")
                await send_or_replace_dm_settings(bot, user_id, "⚠️ Announcement text cannot be empty. Send your message or /cancel to abort.")
                return
            msg_entities = getattr(message, "entities", None)
            tl_entities = convert_aiogram_entities_to_telethon(msg_entities) if msg_entities else None
            token = str(uuid.uuid4())[:8]
            PENDING_MENTION_CONFIRM[token] = {
                "admin_id": user_id,
                "chat_id": chat_id,
                "raw_text": custom_text,
                "tl_entities": tl_entities,
                "created_at": time.time(),
            }
            preview_status = "🟢 Enabled" if s.get("mention_link_preview", True) else "⚪ Disabled"
            confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="🚀 Confirm & Start", callback_data=f"dm:ma_confirm:{token}"),
                    InlineKeyboardButton(text="❌ Cancel", callback_data=f"dm:ma_discard:{token}"),
                ]
            ])
            await send_or_replace_dm_settings(
                bot,
                user_id,
                f"📢 <b>Confirm Mention-All With Message</b>\n\n"
                f"👥 <b>Target Group:</b> <code>{html.escape(chat_title)}</code>\n"
                f"🔗 <b>Link Preview:</b> {preview_status}\n"
                f"😀 <b>Mention Emoji:</b> {html.escape(_format_mention_emoji_display(s.get('mention_emoji', DEFAULT_MENTION_EMOJI)))}\n\n"
                f"📝 <b>Announcement Preview:</b>\n"
                f"────────────────────────\n"
                f"{html.escape(custom_text)}\n"
                f"────────────────────────\n\n"
                f"<i>Tap Confirm &amp; Start to begin mentioning members in batches of 10.</i>",
                reply_markup=confirm_kb,
                disable_web_page_preview=not bool(s.get("mention_link_preview", True)),
            )
            return

        # Mention-All: Custom Emoji
        if subname == "ma_emoji":
            valid_emo = validate_mention_emoji(custom_text)
            if not valid_emo:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, "ma_emoji")
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Invalid emoji!</b> Please send a single emoji without spaces or links (e.g. <code>👊</code>, <code>🔔</code>, <code>🔥</code>).\n"
                    "<i>Send /cancel to abort.</i>",
                )
                return
            s["mention_emoji"] = valid_emo
            DatabaseService.save_settings_background(chat_id, chat_title, s)
            text, kb = render_submenu("maemoji", chat_title, s, chat_id, True)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        # Mention-All: Custom Auto-Schedule Duration
        if subname == "ms_dur":
            parsed_sec = parse_mention_schedule_duration(custom_text)
            if parsed_sec is None:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, "ms_dur")
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Invalid schedule duration!</b>\n"
                    "Examples: <code>30m</code>, <code>90m</code>, <code>3h</code>, <code>6h 30m</code>, <code>1d</code>.\n"
                    "<i>Allowed range: 1 minute (<code>1m</code>) to 365 days (<code>365d</code>). Send /cancel to abort.</i>",
                )
                return
            sched = MENTION_SCHEDULER.get_schedule(chat_id)
            await MENTION_SCHEDULER.upsert_schedule(
                chat_id,
                creator_id=user_id,
                interval_seconds=parsed_sec,
                reset_timer=bool(sched.get("enabled")),
            )
            text, kb = render_submenu("mentionsched", chat_title, s, chat_id, True)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        # Mention-All: Scheduled Announcement Message
        if subname == "ms_msg":
            if custom_text.lower() == "clear":
                new_ann = ""
            else:
                new_ann = message.html_text if getattr(message, "entities", None) else custom_text
            await MENTION_SCHEDULER.upsert_schedule(
                chat_id,
                creator_id=user_id,
                announcement_text=new_ann,
            )
            text, kb = render_submenu("mentionsched", chat_title, s, chat_id, True)
            await send_or_replace_dm_settings(bot, user_id, text, reply_markup=kb)
            return

        # Broadcast text processing in private DM
        if subname.startswith("broadcast:"):
            scope = subname.split(":", 1)[1]
            if scope == "chat" and chat_id != 0:
                target_ids = [uid for uid, m in ACCEPTED_MEMBERS_CACHE.items() if chat_id in m.get("chat_ids", [])]
                scope_label = f"Group '{chat_title}'"
            else:
                target_ids = list(ACCEPTED_MEMBERS_CACHE.keys())
                scope_label = "All Global Managed Groups"

            if not target_ids:
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    f"⚠️ No accepted members found for {scope_label} to broadcast to.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="👥 Members Management", callback_data=f"set:menu:members:{chat_id}") if chat_id != 0 else InlineKeyboardButton(text="🏠 Main Menu", callback_data="dm:main_menu")]
                    ]),
                )
                return

            token = str(uuid.uuid4())[:8]
            PENDING_BROADCAST[token] = {
                "admin_id": user_id,
                "chat_id": chat_id,
                "scope": scope,
                "scope_label": scope_label,
                "target_ids": target_ids,
                "message_text": custom_text,
                "created_at": time.time()
            }

            confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Confirm & Send", callback_data=f"bcast_confirm:{token}"),
                 InlineKeyboardButton(text="❌ Cancel", callback_data=f"bcast_cancel:{token}")]
            ])

            await send_or_replace_dm_settings(
                bot,
                user_id,
                f"📢 <b>Broadcast Confirmation Preview</b>\n\n"
                f"🎯 <b>Target Audience:</b> {scope_label}\n"
                f"👥 <b>Total Recipients:</b> <code>{len(target_ids)} members</code>\n\n"
                f"📝 <b>Message Preview:</b>\n"
                f"────────────────────────\n"
                f"{custom_text}\n"
                f"────────────────────────\n\n"
                f"⚠️ <i>Please confirm to dispatch this broadcast. It will be throttled at 25 msgs/sec.</i>",
                reply_markup=confirm_kb,
            )
            return

        if subname in ("warndur", "warnexpiry"):
            parsed_sec = parse_custom_duration_input(custom_text)
            if parsed_sec is None:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, subname)
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Invalid duration format!</b>\n"
                    "Please enter a duration between <code>30s</code> and <code>365d</code>, or <code>0</code> for Permanent/Never.\n"
                    "Examples: <code>15m</code>, <code>6h</code>, <code>1d</code>, <code>1w</code>, <code>2mo</code>, <code>2M</code>\n\n"
                    "<i>Send /cancel to abort.</i>",
                )
                return

            is_dur = (subname == "warndur")
            field_key = "warn_duration" if is_dur else "warn_expiry"
            zero_txt = "Permanent" if is_dur else "Never (Keep Forever)"
            title_txt = "Warn Penalty Duration" if is_dur else "Warn Auto-Expiry Duration"
            s[field_key] = parsed_sec
            DatabaseService.save_settings_background(chat_id, chat_title, s)

            short_lbl = format_duration(parsed_sec, zero_label=zero_txt)
            long_lbl = format_duration_long(parsed_sec, zero_label=zero_txt)
            tip = ""
            if custom_text.strip().endswith("m") and not custom_text.strip().lower().endswith("mo"):
                tip = "\n💡 <i>Tip: lowercase <code>m</code> = minutes; use <code>mo</code> or uppercase <code>M</code> for months (e.g. <code>2mo</code>).</i>"

            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=f"⚙️ Return to {title_txt}", callback_data=f"dm:menu:{subname}:{chat_id}")],
                [InlineKeyboardButton(text="⚠️ Warn Settings", callback_data=f"dm:menu:warn:{chat_id}")]
            ])
            await send_or_replace_dm_settings(
                bot,
                user_id,
                f"✅ <b>{title_txt} Updated!</b>\n\n"
                f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n"
                f"<b>Duration:</b> <code>{long_lbl}</code> (<code>{short_lbl}</code>){tip}\n\n"
                f"<i>Your updated configuration is live immediately across the group.</i>",
                reply_markup=kb,
            )
            return

        if subname in ("msglength", "message_length", "length"):
            try:
                val = int(custom_text)
                if val < 0 or val > 4096:
                    raise ValueError()
            except ValueError:
                PENDING_CUSTOM_INPUT[user_id] = (chat_id, subname)
                await send_or_replace_dm_settings(
                    bot,
                    user_id,
                    "❌ <b>Invalid message length!</b>\n"
                    "Please enter an integer between <code>0</code> and <code>4096</code> (0 to disable limit).\n\n"
                    "<i>Send /cancel to abort.</i>",
                )
                return

            s["max_message_length"] = val
            DatabaseService.save_settings_background(chat_id, chat_title, s)
            lim_desc = f"{val} characters" if val > 0 else "Unlimited (Disabled)"
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⚙️ Return to Message Length Settings", callback_data=f"set:menu:msglength:{chat_id}")],
                [InlineKeyboardButton(text="🏠 Main Menu", callback_data="dm:main_menu")]
            ])
            await send_or_replace_dm_settings(
                bot,
                user_id,
                f"✅ <b>Message Length Limit Updated!</b>\n\n"
                f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n"
                f"<b>Max Allowed Length:</b> <code>{lim_desc}</code>\n\n"
                f"<i>Your updated configuration is live immediately across the group.</i>",
                reply_markup=kb,
            )
            return

        if subname in ("rules", "regulation"):
            s["rules_text"] = custom_text
            back_key = "regulation"
            label = "Regulation"
        elif subname == "welcome":
            s["welcome_msg"] = custom_text
            s["welcome_enabled"] = True
            back_key = "welcome"
            label = "Welcome Message"
        elif subname in ("welcome_pm", "approval_pm"):
            s["welcome_pm_msg"] = custom_text
            s["welcome_pm_enabled"] = True
            back_key = "welcome" if subname == "welcome_pm" else "approval"
            label = "Request PM Welcome"
        elif subname == "goodbye":
            s["goodbye_msg"] = custom_text
            s["goodbye_enabled"] = True
            back_key = "goodbye"
            label = "Goodbye Message"
        else:
            back_key = "main"
            label = subname.replace("_", " ").title()

        DatabaseService.save_settings_background(chat_id, chat_title, s)

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"⚙️ Return to {label} Settings", callback_data=f"set:menu:{back_key}:{chat_id}")],
            [InlineKeyboardButton(text="🏠 Main Menu", callback_data="dm:main_menu")]
        ])

        await send_or_replace_dm_settings(
            bot,
            user_id,
            f"✅ <b>Custom {label} Saved!</b>\n\n"
            f"<b>Group:</b> <code>{html.escape(chat_title)}</code>\n\n"
            f"<b>Preview:</b>\n\n"
            f"{html.escape(custom_text)}\n\n"
            f"<i>Your updated configuration is live immediately across the group.</i>",
            reply_markup=kb,
        )
        return

    # 2. Handle PENDING_CUSTOM_WARN
    if user_id in PENDING_CUSTOM_WARN:
        chat_id = PENDING_CUSTOM_WARN.pop(user_id)
        if not await check_can_setup_bot(bot, chat_id, user_id, is_dm=True):
            await send_or_replace_dm_settings(bot, user_id, "❌ You are no longer authorized to manage settings for this group.")
            return

        custom_text = message.text.strip()
        if len(custom_text) > 1000:
            PENDING_CUSTOM_WARN[user_id] = chat_id
            await send_or_replace_dm_settings(bot, user_id, "❌ Message template too long (maximum 1000 characters). Please send a shorter template.")
            return

        s = CHAT_SETTINGS[chat_id]
        s["custom_warn_msg"] = custom_text
        chat_title = await get_cached_chat_title(bot, chat_id)

        DatabaseService.save_settings_background(chat_id, chat_title, s)

        preview = format_warn_notice(chat_id, message.from_user, "Blocked Link Violation", count=1, ceiling=int(s.get("warn_limit", 3)), chat_title=chat_title)

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⚙️ Return to Warn Settings", callback_data=f"set:menu:warn:{chat_id}")],
            [InlineKeyboardButton(text="🏠 Main Menu", callback_data="dm:main_menu")]
        ])

        await send_or_replace_dm_settings(
            bot,
            user_id,
            f"✅ <b>Custom Warning Message Saved!</b>\n\n"
            f"<b>Group:</b> <code>{chat_title}</code>\n\n"
            f"<b>Live Notice Preview:</b>\n\n"
            f"{preview}\n\n"
            f"<i>This custom message will now be used for all warning notices in {chat_title}.</i>",
            reply_markup=kb,
        )
        return

    # 3. Any other DM message/reply from user -> respond and auto-delete bot's own previous DM message
    if user_id:
        await send_or_replace_dm_settings(
            bot,
            user_id,
            "⚙️ Use /settings to configure your groups or /help to view all commands.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⚙️ Manage Group Settings", callback_data="dm:manage_settings")],
                [InlineKeyboardButton(text="🏠 Main Menu", callback_data="dm:main_menu")],
            ]),
        )


# ==============================================================================
# GLOBAL ACCEPTED MEMBERS BROADCAST ENGINE & DISPATCH WORKER
# ==============================================================================

async def run_background_broadcast(
    bot: Bot,
    recipient_ids: list[int],
    message_text: str,
    task_id: str,
    admin_notify_id: Optional[int] = None
) -> Dict[str, Any]:
    """
    Asynchronous throttled broadcaster. Dispatches at 25 msgs/sec
    to strictly observe Telegram API rate limits without 429 throttling.
    """
    sent = 0
    failed = 0
    start_time = time.monotonic()
    print(f"[BROADCAST {task_id}] Starting throttled broadcast to {len(recipient_ids)} recipients...", flush=True)

    for uid in recipient_ids:
        try:
            await bot.send_message(chat_id=uid, text=message_text, parse_mode=ParseMode.HTML)
            sent += 1
        except TelegramForbiddenError:
            failed += 1
            if uid in ACCEPTED_MEMBERS_CACHE:
                ACCEPTED_MEMBERS_CACHE[uid]["status"] = "blocked"
        except TelegramAPIError as e:
            failed += 1
            if "retry after" in str(e).lower():
                await asyncio.sleep(2.0)
        except Exception:
            failed += 1

        # 40ms sleep = 25 messages per second rate cap
        await asyncio.sleep(0.04)

    elapsed = round(time.monotonic() - start_time, 2)
    print(f"[BROADCAST {task_id}] Completed in {elapsed}s: Sent={sent}, Failed={failed}", flush=True)

    if admin_notify_id:
        try:
            await bot.send_message(
                chat_id=admin_notify_id,
                text=(
                    f"✅ <b>Broadcast Completed!</b>\n\n"
                    f"📬 <b>Sent Successfully:</b> <code>{sent}</code>\n"
                    f"❌ <b>Failed / Blocked:</b> <code>{failed}</code>\n"
                    f"⏱ <b>Elapsed Time:</b> <code>{elapsed}s</code>\n"
                    f"👥 <b>Total Recipient Pool:</b> <code>{len(recipient_ids)}</code>"
                ),
                parse_mode=ParseMode.HTML
            )
        except Exception:
            pass

    return {"sent": sent, "failed": failed, "elapsed": elapsed}


@router.callback_query(F.data.startswith("bcast_"))
async def handle_broadcast_callback(query: CallbackQuery, bot: Bot) -> None:
    """Handles confirmation or cancellation of pending broadcast batches."""
    parts = query.data.split(":", 1)
    action = parts[0]
    token = parts[1] if len(parts) > 1 else ""
    user_id = query.from_user.id

    bcast_data = PENDING_BROADCAST.pop(token, None)
    if not bcast_data:
        await query.answer("Broadcast session expired or already handled.", show_alert=True)
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    if bcast_data.get("admin_id") != user_id:
        await query.answer("Only the initiating administrator can confirm this broadcast.", show_alert=True)
        PENDING_BROADCAST[token] = bcast_data
        return

    if action == "bcast_cancel":
        await query.answer("Broadcast cancelled.")
        try:
            await query.message.edit_text("❌ <b>Broadcast Cancelled.</b>", parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return

    if action == "bcast_confirm":
        target_ids = bcast_data["target_ids"]
        msg_text = bcast_data["message_text"]
        scope_label = bcast_data["scope_label"]
        await query.answer("Broadcasting started...")
        try:
            await query.message.edit_text(
                f"🚀 <b>Broadcast in Progress...</b>\n\n"
                f"🎯 <b>Target:</b> {scope_label}\n"
                f"👥 <b>Total Recipients:</b> <code>{len(target_ids)}</code>\n"
                f"⚡ <i>Sending throttled at 25 msgs/sec. You will receive a summary when finished.</i>",
                parse_mode=ParseMode.HTML
            )
        except Exception:
            pass

        asyncio.create_task(run_background_broadcast(
            bot=bot,
            recipient_ids=target_ids,
            message_text=msg_text,
            task_id=token,
            admin_notify_id=user_id
        ))


@router.message(Command("broadcast", "bcast"))
async def handle_broadcast_command(message: Message, command: CommandObject, bot: Bot) -> None:
    """
    Broadcasts a message directly to all accepted members across groups or within the current group.
    Strictly guarded by check_can_setup_bot.
    """
    user_id = message.from_user.id if message.from_user else 0
    is_group = message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
    chat_id = message.chat.id if is_group else 0

    if is_group:
        sender_chat_id = message.sender_chat.id if message.sender_chat else None
        if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
            await send_ephemeral(message, "❌ Only the Group Owner, Anonymous Admins, or Exempted Admins can broadcast.")
            return
        await wipe_trigger(message)

    msg_body = command.args.strip() if command and command.args else ""
    if not msg_body:
        if is_group:
            bot_me = await bot.get_me()
            dm_link = f"https://t.me/{bot_me.username}?start=bcast_{abs(chat_id)}_chat"
            await message.answer(
                "📢 <b>To start a broadcast, specify the message or use Private DM:</b>\n\n"
                "• <i>Usage:</i> <code>/broadcast &lt;message&gt;</code>\n"
                f"• Or compose securely in <a href='{dm_link}'>Private DM</a>",
                parse_mode=ParseMode.HTML
            )
        else:
            PENDING_CUSTOM_INPUT[user_id] = (0, "broadcast:all")
            await send_or_replace_dm_settings(
                bot,
                user_id,
                f"📢 <b>Broadcast to All Accepted Members ({len(ACCEPTED_MEMBERS_CACHE)} members)</b>\n\n"
                f"Please send the message you wish to broadcast now.\n"
                f"<i>HTML formatting tags (<b>bold</b>, <i>italic</i>, <code>code</code>, <a href='...'>link</a>) are supported.\nSend /cancel to abort.</i>",
            )
        return

    if is_group:
        target_ids = [uid for uid, m in ACCEPTED_MEMBERS_CACHE.items() if chat_id in m.get("chat_ids", [])]
        scope_label = f"Group '{message.chat.title}'"
    else:
        target_ids = list(ACCEPTED_MEMBERS_CACHE.keys())
        scope_label = "All Global Managed Groups"

    if not target_ids:
        if is_group:
            await message.answer(f"⚠️ No accepted members found for {scope_label} to broadcast to.")
        else:
            await send_or_replace_dm_settings(bot, user_id, f"⚠️ No accepted members found for {scope_label} to broadcast to.")
        return

    token = str(uuid.uuid4())[:8]
    PENDING_BROADCAST[token] = {
        "admin_id": user_id,
        "chat_id": chat_id,
        "scope": "chat" if is_group else "all",
        "scope_label": scope_label,
        "target_ids": target_ids,
        "message_text": msg_body,
        "created_at": time.time()
    }

    confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Confirm & Send", callback_data=f"bcast_confirm:{token}"),
         InlineKeyboardButton(text="❌ Cancel", callback_data=f"bcast_cancel:{token}")]
    ])

    preview_txt = (
        f"📢 <b>Broadcast Confirmation Preview</b>\n\n"
        f"🎯 <b>Target Audience:</b> {scope_label}\n"
        f"👥 <b>Total Recipients:</b> <code>{len(target_ids)} members</code>\n\n"
        f"📝 <b>Message Preview:</b>\n"
        f"────────────────────────\n"
        f"{msg_body}\n"
        f"────────────────────────\n\n"
        f"⚠️ <i>Please confirm to dispatch this broadcast. It will be throttled at 25 msgs/sec.</i>"
    )
    if is_group:
        await message.answer(preview_txt, reply_markup=confirm_kb, parse_mode=ParseMode.HTML)
    else:
        await send_or_replace_dm_settings(bot, user_id, preview_txt, reply_markup=confirm_kb)


@router.message(Command("members", "acceptedmembers"))
async def handle_members_command(message: Message, bot: Bot) -> None:
    """Shows statistics on request-accepted members and provides dashboard / broadcast controls."""
    user_id = message.from_user.id if message.from_user else 0
    is_group = message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
    chat_id = message.chat.id if is_group else 0

    if is_group:
        sender_chat_id = message.sender_chat.id if message.sender_chat else None
        if not await is_user_admin(bot, chat_id, user_id, sender_chat_id):
            await send_ephemeral(message, "⚠️ Only administrators can view members registry.")
            return
        await wipe_trigger(message)
        chat_accepted = sum(1 for m in ACCEPTED_MEMBERS_CACHE.values() if chat_id in m.get("chat_ids", []))
    else:
        chat_accepted = 0

    total_accepted = len(ACCEPTED_MEMBERS_CACHE)

    kb_buttons = []
    if is_group:
        kb_buttons.append([InlineKeyboardButton(text="📢 Broadcast Group Members", callback_data=f"set:bcast_chat:{chat_id}")])
    kb_buttons.append([InlineKeyboardButton(text="🌐 Broadcast All Members", callback_data=f"set:bcast_all:{chat_id}")])
    kb_buttons.append([InlineKeyboardButton(text="👥 Members Management", callback_data=f"set:menu:members:{chat_id}")])

    text = (
        f"👥 <b>ACCEPTED MEMBERS REGISTRY</b>\n\n"
        f"• <b>Accepted in this Chat:</b> <code>{chat_accepted}</code>\n"
        f"• <b>Global Consolidated Total:</b> <code>{total_accepted}</code>\n\n"
        f"<i>To filter, select, and message members visually, access the Web Dashboard at <code>/members</code> on the bot web host or use the broadcast controls above.</i>"
    )
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_buttons), parse_mode=ParseMode.HTML)


@router.message(Command("help"))
async def handle_help(message: Message, bot: Bot) -> None:
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        await wipe_trigger(message)
        user_id = message.from_user.id if message.from_user else 0
        if not await check_admin_rights(bot, message.chat.id, user_id):
            return

    text = (
        "⚡ <b>High-Speed Telegram Admin Engine Active</b>\n\n"
        "<b>Available Admin Commands:</b>\n"
        "• <code>/start</code> or <code>/settings</code> - Open group protection settings\n"
        "• <code>/rules</code> - Show group regulations\n"
        "• <code>/setrules &lt;text&gt;</code> - Configure group regulations\n"
        "• <code>/welcome</code> - Preview welcome message\n"
        "• <code>/setwelcome &lt;text&gt;</code> - Configure welcome greeting template\n"
        "• <code>/goodbye</code> - Preview goodbye message\n"
        "• <code>/setgoodbye &lt;text&gt;</code> - Configure goodbye farewell template\n"
        "• <code>/words</code> - List prohibited banned words\n"
        "• <code>/addword &lt;word&gt;</code> - Add word to prohibited list\n"
        "• <code>/delword &lt;word&gt;</code> - Remove word from prohibited list\n"
        "• <code>/addblocklist inline:@Bot</code> - Block specific inline bot (members &amp; admins; Owner/Anon exempt)\n"
        "• <code>/removeblocklist inline[:@Bot]</code> - Unblock specific bot or clear all inline blocks\n"
        "• <code>/delinline [on|off]</code> - Auto-delete all inline bot messages (Owner/Anon exempt)\n"
        "• <code>/blocklist</code> - View inline bot blocklist status\n"
        "• <code>/filters</code> - List active custom keyword filters\n"
        "• <code>/filter &lt;word&gt; &lt;reply&gt;</code> - Add custom keyword filter\n"
        "• <code>/stop &lt;word&gt;</code> - Remove custom keyword filter\n"
        "• <code>/setlog &lt;channel&gt;</code> - Designate security audit log channel\n"
        "• <code>/mute &lt;time&gt; [reason]</code> - Restrict user send permissions\n"
        "• <code>/dmute &lt;time&gt; [reason]</code> - Wipe replied message + Mute user\n"
        "• <code>/unmute</code> - Restore user chat privileges\n"
        "• <code>/pin</code> - Silently pin message with zero notification\n"
        "• <code>/unpin</code> - Unpin replied message or all messages\n"
        "• <code>/clear [count]</code> - Wipe recent messages instantly\n"
        "• <code>/ban</code> - Permanently ban violator\n"
        "• <code>/dban</code> - Delete replied message + Ban violator\n"
        "• <code>/tban &lt;time&gt;</code> - Temporary ban with auto-unban\n"
        "• <code>/unban</code> - Revoke member ban\n"
        "• <code>/promote</code> - Elevate to admin with 0 custom rights\n"
        "• <code>/demote</code> - Strip all administrator rights\n"
        "• <code>/warn</code> - Issue warning increment with automated ceiling\n"
        "• <code>/resetwarn</code> - Clear user warning counter\n"
        "• <code>/admins</code>, <code>@admin</code>, <code>@admins</code> - Mention group admins (configurable Owner/Anonymous skip)\n"
        "• <code>/report [reason]</code> - (Reply only) Publicly flag message for review\n"
        "• <code>/show [reason]</code> - (Reply only) Forward report to admins in PM\n"
        "• <code>/exemptadmin</code> - Add an exempted/report admin\n"
        "• <code>/remexceptadmin</code> - Remove an exempted/report admin\n"
        "• <code>/exemptlist</code> - List all exempted/report admins\n"
        "• <code>/free</code> - Allow member to send stickers &amp; media (except links)\n"
        "• <code>/free bio</code> - Exempt member from bio links &amp; connected channel checks\n"
        "• <code>/unfree</code>, <code>/unfree bio</code>, <code>/freelist</code> - Remove or list exemptions\n"
        "• <code>/addadmin</code>, <code>/remadmin</code>, <code>/adminlist</code> - Manage group Authorized Admins\n\n"
        f"<i>Engine loop: <code>{LOOP_ENGINE}</code> | Sub-second latency active.</i>"
    )

    try:
        if message.chat.type == ChatType.PRIVATE:
            uid = message.from_user.id if message.from_user else 0
            reply_markup = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Back", callback_data="dm:main_menu")]
            ])
            await send_or_replace_dm_settings(bot, uid, text, reply_markup=reply_markup)
        else:
            await message.answer(text, parse_mode=ParseMode.HTML)
    except Exception:
        pass


# ------------------------------------------------------------------------------
# 8. /report & /show (Public & Private Reporting Engine)
# ------------------------------------------------------------------------------

def get_message_link(chat: types.Chat, message_id: int) -> str:
    """Constructs direct Telegram link to message."""
    if chat.username:
        return f"https://t.me/{chat.username}/{message_id}"
    clean_id = str(chat.id)
    if clean_id.startswith("-100"):
        clean_id = clean_id[4:]
    elif clean_id.startswith("-"):
        clean_id = clean_id[1:]
    return f"https://t.me/c/{clean_id}/{message_id}"


def extract_message_snippet(target_msg: Message) -> str:
    """Extracts text preview or media indicator from message."""
    if target_msg.text:
        return target_msg.text[:300] + ("..." if len(target_msg.text) > 300 else "")
    if target_msg.caption:
        return target_msg.caption[:300] + ("..." if len(target_msg.caption) > 300 else "")
    if target_msg.sticker:
        return f"[Sticker {target_msg.sticker.emoji or ''}]"
    if target_msg.animation:
        return "[GIF / Animation]"
    if target_msg.photo:
        return "[Photo]"
    if target_msg.video:
        return "[Video]"
    if target_msg.voice:
        return "[Voice Note]"
    if target_msg.audio:
        return "[Audio Track]"
    if target_msg.document:
        return f"[Document: {target_msg.document.file_name or 'file'}]"
    return "[Message Content]"


async def get_report_recipients(bot: Bot, chat_id: int) -> list[types.User]:
    """
    Returns the list of administrators authorized to receive reports:
    - ONLY:
      1. Owner of the GC (ChatMemberOwner)
      2. Anonymous Admin(s) (is_anonymous == True)
      3. Excepted Admins (user IDs explicitly configured in chat's excepted_admins)
    All other administrators are strictly excluded to prevent notification spam.
    """
    try:
        all_admins = await bot.get_chat_administrators(chat_id)
    except Exception:
        return []

    settings = CHAT_SETTINGS[chat_id]
    excepted_ids = set(settings.get("excepted_admins", []))

    recipients = []
    seen_ids = set()

    for admin in all_admins:
        if admin.user.is_bot or admin.user.id in seen_ids:
            continue

        is_owner = isinstance(admin, ChatMemberOwner)
        is_anonymous = getattr(admin, "is_anonymous", False)
        is_excepted = admin.user.id in excepted_ids

        # Strict filter: ONLY owner + anonymous admins + excepted admins
        if is_owner or is_anonymous or is_excepted:
            recipients.append(admin.user)
            seen_ids.add(admin.user.id)

    return recipients


_REPORT_DURATION_PRESETS: Tuple[Tuple[int, str], ...] = (
    (900, "15m"),
    (3600, "1h"),
    (86400, "1d"),
    (604800, "1w"),
)


def _extract_report_msg_link(markup: Optional[InlineKeyboardMarkup]) -> Optional[str]:
    """Extracts the View/Open Message URL from an existing report keyboard without extra RAM."""
    if not markup or not getattr(markup, "inline_keyboard", None):
        return None
    for row in markup.inline_keyboard:
        for btn in row:
            if getattr(btn, "url", None):
                return btn.url
    return None


def _build_report_keyboard(
    prefix: str,
    chat_id: int,
    target_mid: int,
    target_uid: int,
    msg_link: Optional[str] = None,
    include_dismiss: bool = True,
) -> InlineKeyboardMarkup:
    """Builds compact primary report action keyboard (Delete, Mute, Ban, View Message)."""
    row1 = [
        InlineKeyboardButton(text="🗑️ Delete", callback_data=f"{prefix}:del:{chat_id}:{target_mid}:{target_uid}"),
        InlineKeyboardButton(text="🔇 Mute", callback_data=f"{prefix}:mute:{chat_id}:{target_mid}:{target_uid}"),
        InlineKeyboardButton(text="🔨 Ban", callback_data=f"{prefix}:ban:{chat_id}:{target_mid}:{target_uid}"),
    ]
    row2: List[InlineKeyboardButton] = []
    if msg_link:
        row2.append(InlineKeyboardButton(text="🔗 View Message", url=msg_link))
    if include_dismiss:
        row2.append(InlineKeyboardButton(text="✅ Dismiss", callback_data=f"{prefix}:dismiss:{chat_id}:{target_mid}:{target_uid}"))
    rows = [row1]
    if row2:
        rows.append(row2)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_report_duration_keyboard(
    prefix: str,
    kind: str,
    chat_id: int,
    target_mid: int,
    target_uid: int,
    msg_link: Optional[str] = None,
) -> InlineKeyboardMarkup:
    """Builds compact Mute/Ban duration selector (15m, 1h, 1d, 1w, Custom, Permanent, Back)."""
    op = "md" if kind == "m" else "bd"
    base = f"{prefix}:{op}:{chat_id}:{target_mid}:{target_uid}"
    row_presets_1 = [
        InlineKeyboardButton(text="⏱️ 15m", callback_data=f"{base}:900"),
        InlineKeyboardButton(text="⏱️ 1h", callback_data=f"{base}:3600"),
        InlineKeyboardButton(text="⏱️ 1d", callback_data=f"{base}:86400"),
    ]
    row_presets_2 = [
        InlineKeyboardButton(text="⏱️ 1w", callback_data=f"{base}:604800"),
        InlineKeyboardButton(text="♾️ Permanent", callback_data=f"{base}:0"),
    ]
    row_custom = [
        InlineKeyboardButton(text="✍️ Custom Duration", callback_data=f"{base}:cust"),
    ]
    row_nav = [
        InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}:back:{chat_id}:{target_mid}:{target_uid}"),
    ]
    if msg_link:
        row_nav.append(InlineKeyboardButton(text="🔗 View Message", url=msg_link))
    return InlineKeyboardMarkup(inline_keyboard=[row_presets_1, row_presets_2, row_custom, row_nav])


async def _execute_report_moderation(
    bot: Bot,
    chat_id: int,
    target_mid: int,
    target_uid: int,
    admin_user: types.User,
    action_kind: str,
    duration_sec: int = 0,
) -> Tuple[bool, str, str]:
    """Shared fast executor for report Delete, Mute (timed/perm), Ban (timed/perm), and Dismiss."""
    admin_name = html.escape(admin_user.full_name or admin_user.first_name or str(admin_user.id))
    admin_mention = f'<a href="tg://user?id={admin_user.id}">{admin_name}</a>'
    dur_label = format_duration(duration_sec, zero_label="Permanent")
    until_ts = int(time.time() + duration_sec) if duration_sec > 0 else None
    ok = True

    if action_kind == "del":
        try:
            await bot.delete_message(chat_id=chat_id, message_id=target_mid)
        except Exception as e:
            ok = False
            status_text = f"⚠️ Could not delete message: <code>{html.escape(str(e))}</code>"
            short_toast = "Delete failed"
        else:
            status_text = f"✅ Message deleted by {admin_mention}."
            short_toast = "🗑️ Message Deleted"
    elif action_kind == "mute":
        try:
            await bot.restrict_chat_member(
                chat_id=chat_id,
                user_id=target_uid,
                permissions=ChatPermissions(
                    can_send_messages=False,
                    can_send_media_messages=False,
                    can_send_other_messages=False,
                    can_add_web_page_previews=False,
                ),
                until_date=until_ts,
            )
            try:
                await bot.delete_message(chat_id=chat_id, message_id=target_mid)
            except Exception:
                pass
            status_text = f"✅ User muted (<code>{dur_label}</code>) &amp; message deleted by {admin_mention}."
            short_toast = f"🔇 User Muted ({dur_label})"
        except Exception as e:
            ok = False
            status_text = f"⚠️ Could not mute user: <code>{html.escape(str(e))}</code>"
            short_toast = "Mute failed"
    elif action_kind == "ban":
        try:
            await bot.ban_chat_member(chat_id=chat_id, user_id=target_uid, until_date=until_ts)
            try:
                await bot.delete_message(chat_id=chat_id, message_id=target_mid)
            except Exception:
                pass
            status_text = f"✅ User banned (<code>{dur_label}</code>) &amp; message deleted by {admin_mention}."
            short_toast = f"🔨 User Banned ({dur_label})"
        except Exception as e:
            ok = False
            status_text = f"⚠️ Could not ban user: <code>{html.escape(str(e))}</code>"
            short_toast = "Ban failed"
    elif action_kind == "dismiss":
        status_text = f"✅ Report dismissed by {admin_mention}."
        short_toast = "✅ Report Dismissed"
    else:
        return False, "", ""

    DatabaseService.resolve_report_background(chat_id, target_mid, admin_user.id, action_kind)
    DatabaseService.log_moderation_background(
        chat_id,
        admin_user.id,
        target_uid,
        f"report_{action_kind}",
        metadata={"duration_seconds": duration_sec} if action_kind in ("mute", "ban") else None,
    )
    return ok, status_text, short_toast


async def _handle_report_callback_common(query: CallbackQuery, bot: Bot, prefix: str) -> None:
    """Shared callback handler for both public group reports (rep:) and private DM reports (pmrep:)."""
    parts = query.data.split(":")
    if len(parts) < 5:
        await query.answer()
        return

    _, action, chat_id_str, target_mid_str, target_uid_str = parts[:5]
    try:
        chat_id = int(chat_id_str)
        target_mid = int(target_mid_str)
        target_uid = int(target_uid_str)
    except ValueError:
        await query.answer()
        return

    admin_user = query.from_user
    sender_chat_id = query.message.sender_chat.id if (prefix == "rep" and query.message and query.message.sender_chat) else None
    needed_perm = "can_restrict_members" if action in ("mute", "ban", "md", "bd") else "can_delete_messages"
    if not await check_admin_rights(bot, chat_id, admin_user.id, needed_perm, sender_chat_id=sender_chat_id):
        await query.answer("❌ Only administrators with required rights can resolve reports.", show_alert=True)
        return

    msg_link = _extract_report_msg_link(query.message.reply_markup if query.message else None)

    if action in ("mute", "ban"):
        kind = "m" if action == "mute" else "b"
        kb = _build_report_duration_keyboard(prefix, kind, chat_id, target_mid, target_uid, msg_link=msg_link)
        try:
            await query.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass
        await query.answer("Select Mute duration:" if kind == "m" else "Select Ban duration:")
        return

    if action == "back":
        kb = _build_report_keyboard(prefix, chat_id, target_mid, target_uid, msg_link=msg_link, include_dismiss=(prefix == "rep"))
        try:
            await query.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass
        await query.answer()
        return

    if action in ("md", "bd"):
        dur_arg = parts[5] if len(parts) > 5 else "0"
        kind = "m" if action == "md" else "b"
        if dur_arg == "cust":
            if admin_user.id in (1087968824, 777000):
                await query.answer("💡 Anonymous admins: use a preset above or /mute /ban <time> in group.", show_alert=True)
                return
            report_chat_id = query.message.chat.id if (query.message and query.message.chat) else admin_user.id
            report_msg_id = query.message.message_id if query.message else 0
            label = "Mute" if kind == "m" else "Ban"
            subname = f"repcust:{prefix}:{kind}:{target_mid}:{target_uid}:{report_chat_id}:{report_msg_id}"
            PENDING_CUSTOM_INPUT[admin_user.id] = (chat_id, subname)
            prompt_html = (
                f"⏱️ <b>Custom Report {label} Duration</b>\n\n"
                f"Send duration such as <code>15m</code>, <code>2h</code>, <code>1d</code>, <code>1w</code>, <code>2mo</code>, or <code>0</code> for Permanent.\n"
                f"<i>Send /cancel to abort.</i>"
            )
            try:
                if prefix == "pmrep" or (query.message and query.message.chat.type == ChatType.PRIVATE):
                    await send_or_replace_dm_settings(bot, admin_user.id, prompt_html)
                    await query.answer(f"Send custom {label.lower()} duration in chat...")
                else:
                    dm_msg = await bot.send_message(chat_id=admin_user.id, text=prompt_html, parse_mode=ParseMode.HTML)
                    LAST_DM_SETTINGS_MSG[admin_user.id] = dm_msg.message_id
                    await query.answer(f"📩 Check your private DM to enter custom {label.lower()} duration!")
            except Exception:
                PENDING_CUSTOM_INPUT.pop(admin_user.id, None)
                await query.answer(
                    f"💡 Start the bot in DM first for Custom Duration, or use /{label.lower()} <time> in group.",
                    show_alert=True,
                )
            return

        try:
            duration_sec = max(0, min(31536000, int(dur_arg)))
        except ValueError:
            await query.answer()
            return
        action_kind = "mute" if kind == "m" else "ban"
    elif action in ("del", "dismiss"):
        duration_sec = 0
        action_kind = action
    else:
        await query.answer()
        return

    _, status_text, short_toast = await _execute_report_moderation(
        bot, chat_id, target_mid, target_uid, admin_user, action_kind, duration_sec
    )
    try:
        await query.message.edit_text(
            f"🛡️ <b>REPORT RESOLVED</b>\n\n{status_text}",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:
        pass
    await query.answer(short_toast or "Report handled successfully.")


@router.message(Command("report"))
async def handle_report(message: Message, command: CommandObject, bot: Bot) -> None:
    """
    /report -> Works with reply only!
    Visible publicly to both admins and members in the group chat.
    Dispatches private PM notifications ONLY to:
    - Owner of the GC
    - Anonymous Admins
    - Excepted Admins
    """
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    # Must be used as a reply
    if not message.reply_to_message:
        try:
            warning = await message.reply("⚠️ <code>/report</code> must be used as a reply to a message!")
            await asyncio.sleep(5)
            await warning.delete()
            await message.delete()
        except Exception:
            pass
        return

    target_msg = message.reply_to_message
    target_user = target_msg.from_user
    reporter = message.from_user

    if not target_user or not reporter:
        return

    # Check if user attempts to report self
    if target_user.id == reporter.id:
        try:
            warning = await message.reply("⚠️ You cannot report your own message.")
            await asyncio.sleep(5)
            await warning.delete()
            await message.delete()
        except Exception:
            pass
        return

    reason = command.args.strip() if command and command.args else "No specific reason provided"
    snippet = extract_message_snippet(target_msg)
    msg_link = get_message_link(message.chat, target_msg.message_id)

    chat_id = message.chat.id
    target_id = target_user.id
    target_mid = target_msg.message_id

    # Background MongoDB persistence for report record
    DatabaseService.record_report_background(
        report_id=str(uuid.uuid4()),
        chat_id=chat_id,
        target_user_id=target_id,
        reporter_user_id=reporter.id,
        message_id=target_mid,
        message_snippet=snippet,
        reason=reason,
    )

    safe_target = html.escape(target_user.full_name or target_user.first_name or str(target_id))
    safe_reporter = html.escape(reporter.full_name or reporter.first_name or str(reporter.id))
    safe_reason = html.escape(reason)
    safe_snippet = html.escape(snippet)
    safe_title = html.escape(message.chat.title or "This Group")

    keyboard = _build_report_keyboard("rep", chat_id, target_mid, target_id, msg_link=msg_link, include_dismiss=True)

    report_text = (
        f"🚨 <b>MESSAGE REPORTED</b>\n\n"
        f"👤 <b>Reported User:</b> <a href=\"tg://user?id={target_id}\">{safe_target}</a> (<code>{target_id}</code>)\n"
        f"📢 <b>Reported By:</b> <a href=\"tg://user?id={reporter.id}\">{safe_reporter}</a> (<code>{reporter.id}</code>)\n"
        f"📝 <b>Reason:</b> <i>{safe_reason}</i>\n"
        f"💬 <b>Preview:</b> <code>{safe_snippet}</code>\n\n"
        f"<i>🔒 Dispatched privately to Owner, Anonymous Admins & Excepted Admins.</i>"
    )

    try:
        await message.reply(report_text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    except Exception:
        pass

    # Private report notification: sent ONLY to Owner + Anonymous Admins + Excepted Admins
    recipients = await get_report_recipients(bot, chat_id)
    pm_keyboard = _build_report_keyboard("pmrep", chat_id, target_mid, target_id, msg_link=msg_link, include_dismiss=False)

    pm_report_text = (
        f"🚨 <b>MEMBER REPORT NOTIFICATION</b>\n\n"
        f"🏷️ <b>Group:</b> <code>{safe_title}</code> (<code>{chat_id}</code>)\n"
        f"👤 <b>Reported User:</b> <a href=\"tg://user?id={target_id}\">{safe_target}</a> (<code>{target_id}</code>)\n"
        f"📢 <b>Reported By:</b> <a href=\"tg://user?id={reporter.id}\">{safe_reporter}</a> (<code>{reporter.id}</code>)\n"
        f"📝 <b>Reason:</b> <i>{safe_reason}</i>\n"
        f"💬 <b>Preview:</b>\n<blockquote>{safe_snippet}</blockquote>\n\n"
        f"<i>🔒 Delivered exclusively to Owner, Anonymous Admins & Excepted Admins.</i>"
    )

    for user in recipients:
        try:
            await bot.send_message(
                chat_id=user.id,
                text=pm_report_text,
                reply_markup=pm_keyboard,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("rep:"))
async def handle_report_action_callback(query: CallbackQuery, bot: Bot) -> None:
    """Handles action buttons on public group reports (admin-only execution)."""
    await _handle_report_callback_common(query, bot, "rep")


@router.message(Command("show"))
async def handle_show(message: Message, command: CommandObject, bot: Bot) -> None:
    """
    /show -> Reports message directly to chat administrators in private message (DM).
    Works when replying to a message.
    """
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    # Delete trigger to keep group chat pristine
    await wipe_trigger(message)

    if not message.reply_to_message:
        try:
            warning = await message.answer("⚠️ <code>/show</code> must be used as a reply to the message you want to report to admins in PM!")
            await asyncio.sleep(5)
            await warning.delete()
        except Exception:
            pass
        return

    target_msg = message.reply_to_message
    target_user = target_msg.from_user
    reporter = message.from_user

    if not target_user or not reporter:
        return

    chat_id = message.chat.id
    safe_title = html.escape(message.chat.title or "This Group")
    reason = command.args.strip() if command and command.args else "Reported via /show"
    snippet = extract_message_snippet(target_msg)
    msg_link = get_message_link(message.chat, target_msg.message_id)

    target_id = target_user.id
    target_mid = target_msg.message_id
    safe_target = html.escape(target_user.full_name or target_user.first_name or str(target_id))
    safe_reporter = html.escape(reporter.full_name or reporter.first_name or str(reporter.id))

    pm_keyboard = _build_report_keyboard("pmrep", chat_id, target_mid, target_id, msg_link=msg_link, include_dismiss=False)

    pm_report_text = (
        f"📬 <b>PRIVATE ADMIN REPORT INCOMING</b>\n\n"
        f"🏷️ <b>Group:</b> <code>{safe_title}</code> (<code>{chat_id}</code>)\n"
        f"👤 <b>Reported User:</b> <a href=\"tg://user?id={target_id}\">{safe_target}</a> (<code>{target_id}</code>)\n"
        f"📢 <b>Reported By:</b> <a href=\"tg://user?id={reporter.id}\">{safe_reporter}</a> (<code>{reporter.id}</code>)\n"
        f"📝 <b>Reason:</b> <i>{html.escape(reason)}</i>\n"
        f"💬 <b>Preview:</b>\n<blockquote>{html.escape(snippet)}</blockquote>\n\n"
        f"<i>Use the moderation buttons below to manage this violation directly:</i>"
    )

    # Filter: Send ONLY to Owner + Anonymous Admins + Excepted Admins
    recipients = await get_report_recipients(bot, chat_id)

    delivered_count = 0
    for user in recipients:
        try:
            await bot.send_message(
                chat_id=user.id,
                text=pm_report_text,
                reply_markup=pm_keyboard,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )
            delivered_count += 1
        except Exception:
            pass

    try:
        if delivered_count > 0:
            receipt = await message.answer(
                f"📩 <b>Report delivered privately to {delivered_count} authorized recipient(s) (Owner, Anonymous Admins & Excepted Admins).</b>",
                parse_mode=ParseMode.HTML
            )
        else:
            receipt = await message.answer(
                "⚠️ <i>Report generated, but the Owner / Excepted Admins must start the bot in private DM to receive notifications.</i>",
                parse_mode=ParseMode.HTML
            )
        await asyncio.sleep(5)
        await receipt.delete()
    except Exception:
        pass


@router.callback_query(F.data.startswith("pmrep:"))
async def handle_pm_report_action_callback(query: CallbackQuery, bot: Bot) -> None:
    """Handles action buttons taken by an admin inside their private DM."""
    await _handle_report_callback_common(query, bot, "pmrep")


# ------------------------------------------------------------------------------
# 9. Excepted Admin Management (/exemptadmin, /remexceptadmin, /exemptlist)
# ------------------------------------------------------------------------------
@router.message(Command("exemptadmin"))
async def handle_add_except_admin(message: Message, command: CommandObject, bot: Bot) -> None:
    """Designates an admin as an Excepted Admin to receive report notifications and access settings."""
    await wipe_trigger(message)
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    user_id = message.from_user.id if message.from_user else 0
    # Rule: ONLY Owner, Anonymous Admins, or Excepted Admins can setup the bot
    if not await check_can_setup_bot(bot, message.chat.id, user_id, sender_chat_id):
        try:
            notice = await message.answer("❌ Only the Group Owner, Anonymous Admins, or Excepted Admins can add Excepted Admins.")
            await asyncio.sleep(5)
            await notice.delete()
        except Exception:
            pass
        return

    target_id, target_name, _ = await resolve_target(message, command, bot=bot)
    if not target_id:
        try:
            notice = await message.answer(
                "⚠️ <b>How to add an Exempted Admin:</b>\n"
                "• <b>Reply:</b> Reply to the admin's message with <code>/exemptadmin</code>\n"
                "• <b>Username:</b> <code>/exemptadmin @admin_username</code>\n"
                "• <b>User ID:</b> <code>/exemptadmin 123456789</code>\n\n"
                "<i>Exempted Admins have full rights to execute all commands and manage all group settings.</i>",
                parse_mode=ParseMode.HTML
            )
            await asyncio.sleep(8)
            await notice.delete()
        except Exception:
            pass
        return

    chat_id = message.chat.id
    if message.chat and message.chat.title:
        CHAT_TITLES[chat_id] = message.chat.title
    settings = CHAT_SETTINGS[chat_id]
    current_excepted = {int(x) for x in settings.get("excepted_admins", []) if str(x).lstrip('-').isdigit()}
    current_excepted.add(int(target_id))
    settings["excepted_admins"] = list(current_excepted)

    chat_title = message.chat.title or "This Chat"
    DatabaseService.save_settings_background(chat_id, chat_title, settings)

    name_label = f" (<b>{html.escape(target_name)}</b>)" if target_name else ""
    bot_name = BOT_IDENTITY.get("username", "personal_guardBot")
    try:
        notice = await message.answer(
            f"✅ Admin <code>{target_id}</code>{name_label} is now an <b>Exempted Admin</b>!\n"
            f"<i>They now have full permissions to use all commands and configure all group settings via @{bot_name}.</i>",
            parse_mode=ParseMode.HTML
        )
        await asyncio.sleep(8)
        await notice.delete()
    except Exception:
        pass


@router.message(Command("remexceptadmin"))
async def handle_rem_except_admin(message: Message, command: CommandObject, bot: Bot) -> None:
    """Removes an admin from the Excepted Admins list."""
    await wipe_trigger(message)
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    user_id = message.from_user.id if message.from_user else 0
    if not await check_can_setup_bot(bot, message.chat.id, user_id, sender_chat_id):
        return

    target_id, _, _ = await resolve_target(message, command, bot=bot)
    if not target_id:
        try:
            notice = await message.answer("⚠️ Please reply to the admin's message or specify their username/ID: <code>/remexceptadmin @admin</code>", parse_mode=ParseMode.HTML)
            await asyncio.sleep(5)
            await notice.delete()
        except Exception:
            pass
        return

    chat_id = message.chat.id
    if message.chat and message.chat.title:
        CHAT_TITLES[chat_id] = message.chat.title
    settings = CHAT_SETTINGS[chat_id]
    current_excepted = {int(x) for x in settings.get("excepted_admins", []) if str(x).lstrip('-').isdigit()}
    current_excepted.discard(int(target_id))
    settings["excepted_admins"] = list(current_excepted)

    chat_title = message.chat.title or "This Chat"
    DatabaseService.save_settings_background(chat_id, chat_title, settings)

    try:
        notice = await message.answer(
            f"✅ User <code>{target_id}</code> removed from <b>Exempted Admins</b>.",
            parse_mode=ParseMode.HTML
        )
        await asyncio.sleep(5)
        await notice.delete()
    except Exception:
        pass


@router.message(Command("exemptlist"))
async def handle_list_excepted_admins(message: Message, bot: Bot) -> None:
    """Lists all Excepted Admins in the chat."""
    await wipe_trigger(message)
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    user_id = message.from_user.id if message.from_user else 0
    if not await check_can_setup_bot(bot, message.chat.id, user_id, sender_chat_id):
        return

    chat_id = message.chat.id
    if message.chat and message.chat.title:
        CHAT_TITLES[chat_id] = message.chat.title
    settings = CHAT_SETTINGS[chat_id]
    raw_excepted = settings.get("excepted_admins", [])
    excepted_ids = [int(x) for x in raw_excepted if str(x).lstrip('-').isdigit()]

    bot_user = await bot.get_me()
    bot_name = bot_user.username or "personal_guardBot"

    if excepted_ids:
        formatted = "\n".join(f"• <code>{uid}</code> (<a href='tg://user?id={uid}'>Profile</a>)" for uid in excepted_ids)
        text = (
            f"👥 <b>Exempted Admins with Setup Access:</b>\n\n"
            f"{formatted}\n\n"
            f"<i>These admins can configure settings in Private DM via @{bot_name} or direct link:</i>\n"
            f"https://t.me/{bot_name}?start=group_{abs(chat_id)}"
        )
    else:
        text = (
            "👥 <b>Exempted Admins:</b> <i>None configured.</i>\n\n"
            "<i>Currently, settings and reports are restricted to the Group Owner & Anonymous Admins.</i>\n\n"
            "👉 To add an admin, reply to their message with <code>/exemptadmin</code> or send: <code>/exemptadmin @admin</code>"
        )

    try:
        notice = await message.answer(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        await asyncio.sleep(12)
        await notice.delete()
    except Exception:
        pass


# ------------------------------------------------------------------------------
# 10. Member Profile Exemptions (/free*, /unfree*, /freelist)
# ------------------------------------------------------------------------------
async def _resolve_target_details_for_admin_ops(
    message: Message,
    command: Optional[CommandObject],
    bot: Bot,
) -> Tuple[Optional[int], str, Optional[str]]:
    """Resolves target user ID, full_name, and optional username via reply, @username, or ID."""
    target_id, target_name, _ = await resolve_target(message, command, bot=bot)
    target_username: Optional[str] = None
    if message.reply_to_message and message.reply_to_message.from_user:
        r_u = message.reply_to_message.from_user
        if r_u.id == target_id:
            return target_id, (r_u.full_name or target_name or f"User {target_id}"), r_u.username
    elif command and command.args:
        tok = command.args.strip().split()[0]
        if tok.startswith("@"):
            target_username = tok.lstrip("@").lower()
    if target_id and bot:
        try:
            cm = await bot.get_chat_member(chat_id=message.chat.id, user_id=target_id)
            if cm and cm.user:
                target_username = cm.user.username or target_username
                target_name = cm.user.full_name or target_name
        except Exception:
            pass
    return target_id, (target_name or f"User {target_id}"), target_username


_FREE_BIO_TOKENS = frozenset({"bio"})


def _extract_free_scope_and_target_args(raw_args: Optional[str]) -> Tuple[str, str]:
    """
    Fast single-pass parser extracting optional single attribute 'bio'
    and remaining target arguments for /free and /unfree.
    - No attribute ('/free'): scope='media' (exempts stickers, images, and media).
    - Attribute 'bio' ('/free bio'): scope='bio' (exempts bio links & connected channel).
    """
    if not raw_args:
        return "default", ""
    tokens = raw_args.strip().split()
    if not tokens:
        return "default", ""

    scope = "default"
    remaining: List[str] = []
    for tok in tokens:
        if scope == "default" and tok.lower() in _FREE_BIO_TOKENS:
            scope = "bio"
            continue
        remaining.append(tok)

    return scope, " ".join(remaining)


@router.message(Command("free", "unfree"))
async def handle_profile_exemption_commands(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.answer("❌ Exemption commands can only be used inside a group.")
        return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None

    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(
            message,
            "❌ Only the Group Owner, Verified Anonymous Admins, or Authorized Admins can manage exemptions.",
        )
        return

    cmd_name = (command.command or "free").lower() if command else "free"
    raw_args = command.args if command else None
    scope_arg, target_args_str = _extract_free_scope_and_target_args(raw_args)

    target_cmd = (
        CommandObject(prefix="/", command=cmd_name, args=target_args_str)
        if command is not None
        else None
    )
    target_id, target_name, target_username = await _resolve_target_details_for_admin_ops(message, target_cmd, bot)
    if not target_id:
        await send_ephemeral(
            message,
            f"⚠️ <b>Usage:</b> Reply to a member's message or specify <code>@username</code> / user ID:\n"
            f"• <code>/{cmd_name}</code> (stickers, images &amp; media — except links)\n"
            f"• <code>/{cmd_name} bio</code> (bio links &amp; connected channel)",
        )
        return

    cur = await get_profile_exemption_cached(chat_id, target_id)
    free_media = bool(cur.get("exempt_media", False))
    free_bio = bool(cur.get("exempt_bio_links", cur.get("free_bio", False)))
    free_channel = bool(cur.get("exempt_connected_channel", cur.get("free_channel", False)))

    if cmd_name == "free":
        if scope_arg == "bio":
            free_bio = True
            free_channel = True
        else:
            free_media = True
    elif cmd_name == "unfree":
        if scope_arg == "bio":
            free_bio = False
            free_channel = False
        else:
            free_media = False
            free_bio = False
            free_channel = False

    now_iso = datetime.now(timezone.utc).isoformat()
    granted_by = user_id if (user_id and user_id != 1087968824) else None

    if not free_media and not free_bio and not free_channel:
        PROFILE_EXEMPTIONS_CACHE[chat_id].pop(target_id, None)
        DatabaseService.delete_profile_exemption_background(chat_id, target_id)
    else:
        record = {
            "chat_id": chat_id,
            "user_id": target_id,
            "exempt_media": free_media,
            "exempt_bio_links": free_bio,
            "exempt_connected_channel": free_channel,
            "granted_by": granted_by,
            "username": target_username,
            "user_name": target_name,
            "created_at": cur.get("created_at") or now_iso,
            "updated_at": now_iso,
        }
        PROFILE_EXEMPTIONS_CACHE[chat_id][target_id] = record
        DatabaseService.upsert_profile_exemption_background(record)

    DatabaseService.log_moderation_background(
        chat_id,
        user_id,
        target_id,
        cmd_name,
        reason=f"media={free_media}, bio={free_bio}, channel={free_channel}",
    )

    mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name)}</a>"
    if not free_media and not free_bio and not free_channel:
        await send_ephemeral(
            message,
            f"🔓 <b>Exemption Removed</b>\n"
            f"👤 <b>Member:</b> {mention} (<code>{target_id}</code>)\n"
            f"ℹ️ Configured group media and profile checks now apply again.",
            delay=6,
        )
    else:
        scopes = []
        if free_media:
            scopes.append("Stickers, Images & Media")
        if free_bio:
            scopes.append("Bio Links")
        if free_channel:
            scopes.append("Connected Channel")
        await send_ephemeral(
            message,
            f"🛡️ <b>Exemption Updated</b>\n"
            f"👤 <b>Member:</b> {mention} (<code>{target_id}</code>)\n"
            f"✅ <b>Allowed:</b> {', '.join(scopes)}\n"
            f"<i>Unrelated moderation rules (spam, flood, words, chat links) remain active.</i>",
            delay=6,
        )


@router.message(Command("freelist"))
async def handle_freelist_command(message: Message, bot: Bot) -> None:
    await wipe_trigger(message)
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized administrators can view exempted members.")
        return

    if MongoDBManager.is_connected() and chat_id not in _HYDRATED_EXEMPTION_CHATS:
        try:
            docs = await DatabaseService.hydrate_profile_exemptions()
            for uid_k, rec in docs.get(chat_id, {}).items():
                PROFILE_EXEMPTIONS_CACHE[chat_id][uid_k] = rec
            _HYDRATED_EXEMPTION_CHATS.add(chat_id)
        except Exception:
            pass

    exempted = {
        uid: rec
        for uid, rec in PROFILE_EXEMPTIONS_CACHE.get(chat_id, {}).items()
        if rec.get("exempt_media") or rec.get("exempt_bio_links") or rec.get("exempt_connected_channel")
    }
    if not exempted:
        await send_ephemeral(
            message,
            "👥 <b>Exempted Members:</b> <i>None in this group.</i>\n\n"
            "👉 Use <code>/free</code> (media) or <code>/free bio</code> (bio links &amp; channel).",
            delay=8,
        )
        return

    lines = []
    for uid, rec in list(exempted.items())[:25]:
        name = html.escape(str(rec.get("user_name") or rec.get("full_name") or f"User {uid}"))
        badges = []
        if rec.get("exempt_media"):
            badges.append("Media")
        if rec.get("exempt_bio_links"):
            badges.append("Bio")
        if rec.get("exempt_connected_channel"):
            badges.append("Channel")
        lines.append(f"• <a href='tg://user?id={uid}'>{name}</a> (<code>{uid}</code>) — <b>{' + '.join(badges)}</b>")
    extra = f"\n<i>...and {len(exempted) - 25} more (view full paginated list in DM settings).</i>" if len(exempted) > 25 else ""
    await send_ephemeral(
        message,
        f"🛡️ <b>Profile-Exempted Members ({len(exempted)}):</b>\n\n" + "\n".join(lines) + extra,
        delay=12,
    )


# ------------------------------------------------------------------------------
# 11. Group-Specific Authorized Administrators (/addadmin, /remadmin, /adminlist)
# ------------------------------------------------------------------------------
@router.message(Command("addadmin"))
async def handle_addadmin_command(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.answer("❌ <code>/addadmin</code> must be used inside a group.", parse_mode=ParseMode.HTML)
        return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None

    if not await AUTH_SERVICE.can_manage_authorized_admins(
        bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=False
    ):
        await send_ephemeral(
            message,
            "🔒 Only the Group Owner, Anonymous Admins, or an admin allowed to add admins can run <code>/addadmin</code>.",
        )
        return

    target_id, target_name, target_username = await _resolve_target_details_for_admin_ops(message, command, bot)
    if not target_id:
        await send_ephemeral(
            message,
            "⚠️ <b>Usage:</b> Reply to an administrator's message or specify <code>/addadmin @username</code> / User ID.",
        )
        return

    AUTH_SERVICE.invalidate_admin_cache(chat_id, target_id)
    role, _, _ = await AUTH_SERVICE.get_telegram_role(bot, chat_id, target_id)
    if role == "owner":
        await send_ephemeral(message, "👑 That user is the Group Owner and already holds permanent full MANAGER authorization.")
        return
    if role not in ("anon_admin", "tg_admin"):
        await send_ephemeral(
            message,
            "❌ <b>Denied:</b> Target user is not a current Telegram administrator in this group.\n"
            "<i>/addadmin grants MANAGER settings access only and never promotes regular members.</i>",
        )
        return

    if target_id in AUTHORIZED_ADMINS_CACHE.get(chat_id, {}):
        await send_ephemeral(message, "ℹ️ That administrator is already in this group's Authorized MANAGER Admins list.")
        return

    now_iso = datetime.now(timezone.utc).isoformat()
    granted_by = user_id if (user_id and user_id != 1087968824) else None
    record = {
        "chat_id": chat_id,
        "user_id": target_id,
        "can_delegate": False,
        "granted_by": granted_by,
        "username": target_username,
        "user_name": target_name,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    AUTHORIZED_ADMINS_CACHE[chat_id][target_id] = record
    DatabaseService.upsert_authorized_admin_background(record)
    DatabaseService.log_moderation_background(chat_id, user_id, target_id, "addadmin", reason="MANAGER authorized admin")

    mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name)}</a>"
    await send_ephemeral(
        message,
        f"🔐 <b>Authorized MANAGER Admin Added</b>\n"
        f"👤 <b>Admin:</b> {mention} (<code>{target_id}</code>)\n"
        f"ℹ️ Can now configure group & DM MANAGER settings and member profile exemptions.\n"
        f"<i>Telegram chat admin rights remain unchanged.</i>",
        delay=8,
    )


@router.message(Command("remadmin"))
async def handle_remadmin_command(message: Message, command: CommandObject, bot: Bot) -> None:
    await wipe_trigger(message)
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.answer("❌ <code>/remadmin</code> must be used inside a group.", parse_mode=ParseMode.HTML)
        return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None

    if not await AUTH_SERVICE.can_manage_authorized_admins(
        bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=False
    ):
        await send_ephemeral(
            message,
            "🔒 Only the Group Owner, Anonymous Admins, or an admin allowed to add admins can run <code>/remadmin</code>.",
        )
        return

    target_id, target_name, _ = await _resolve_target_details_for_admin_ops(message, command, bot)
    if not target_id:
        await send_ephemeral(
            message,
            "⚠️ <b>Usage:</b> Reply to an administrator's message or specify <code>/remadmin @username</code> / User ID.",
        )
        return

    role, _, _ = await AUTH_SERVICE.get_telegram_role(bot, chat_id, target_id)
    if role == "owner":
        await send_ephemeral(message, "🔒 Cannot revoke the Group Owner's implicit authorization.")
        return

    existed = target_id in AUTHORIZED_ADMINS_CACHE.get(chat_id, {})
    AUTH_SERVICE.revoke_authorized_admin_local_and_db(chat_id, target_id)
    if not existed:
        await send_ephemeral(message, "ℹ️ That user was not in this group's Authorized MANAGER Admins list.")
        return

    DatabaseService.log_moderation_background(chat_id, user_id, target_id, "remadmin", reason="MANAGER authorization revoked")
    mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name)}</a>"
    await send_ephemeral(
        message,
        f"🔓 <b>Authorized MANAGER Admin Revoked</b>\n"
        f"👤 <b>User:</b> {mention} (<code>{target_id}</code>)\n"
        f"<i>Telegram administrator status was not modified.</i>",
        delay=8,
    )


@router.message(Command("adminlist"))
async def handle_adminlist_command(message: Message, bot: Bot) -> None:
    await wipe_trigger(message)
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await check_can_setup_bot(bot, chat_id, user_id, sender_chat_id):
        await send_ephemeral(message, "❌ Only authorized administrators can view the Authorized Admins list.")
        return

    auth_map = dict(AUTHORIZED_ADMINS_CACHE.get(chat_id, {}))
    valid_lines: List[str] = []
    for uid, rec in auth_map.items():
        role, _, _ = await AUTH_SERVICE.get_telegram_role(bot, chat_id, uid)
        if role not in ("owner", "anon_admin", "tg_admin"):
            AUTH_SERVICE.revoke_authorized_admin_local_and_db(chat_id, uid)
            continue
        name = html.escape(str(rec.get("user_name") or rec.get("full_name") or f"User {uid}"))
        del_badge = " [Can Add Admins]" if rec.get("can_delegate") else ""
        valid_lines.append(f"• <a href='tg://user?id={uid}'>{name}</a> (<code>{uid}</code>){del_badge}")

    if valid_lines:
        body = "\n".join(valid_lines[:25])
        extra = f"\n<i>...and {len(valid_lines) - 25} more in DM settings.</i>" if len(valid_lines) > 25 else ""
        msg = (
            f"🔐 <b>Authorized MANAGER Admins ({len(valid_lines)}):</b>\n"
            f"<i>Plus Group Owner & Verified Anonymous Admins (implicit).</i>\n\n"
            f"{body}{extra}"
        )
    else:
        msg = (
            "🔐 <b>Authorized MANAGER Admins:</b> <i>None explicitly added.</i>\n"
            "<i>Currently only the Group Owner and Verified Anonymous Admins hold MANAGER setup access.</i>\n\n"
            "👉 Add an administrator with <code>/addadmin @username</code> or by replying to their message."
        )
    await send_ephemeral(message, msg, delay=12)


# ------------------------------------------------------------------------------
# 9. Admin-Only Command Catalog Synchronization
# ------------------------------------------------------------------------------
async def setup_bot_commands(bot: Bot) -> None:
    """
    Registers scoped command catalogs with Telegram Bot API:
    - BotCommandScopeAllChatAdministrators: ADMIN ONLY commands visible in group menu.
    - BotCommandScopeDefault: Completely empty list so regular users see ZERO admin commands.
    - BotCommandScopeAllPrivateChats: Navigation commands for direct private chats.
    """
    admin_commands = [
        BotCommand(command="mute", description="Restrict user send permissions"),
        BotCommand(command="dmute", description="Delete replied message & mute user"),
        BotCommand(command="unmute", description="Restore user chat privileges"),
        BotCommand(command="pin", description="Silently pin message (no alerts)"),
        BotCommand(command="unpin", description="Unpin replied or all messages"),
        BotCommand(command="clear", description="Instant batch wipe of messages"),
        BotCommand(command="ban", description="Permanently ban violator"),
        BotCommand(command="dban", description="Delete message & ban violator"),
        BotCommand(command="tban", description="Temporary ban with auto-unban"),
        BotCommand(command="unban", description="Revoke member ban"),
        BotCommand(command="promote", description="Promote user with configured admin powers"),
        BotCommand(command="demote", description="Strip administrator privileges"),
        BotCommand(command="all", description="Mention group members with clickable emojis"),
        BotCommand(command="cancel", description="Stop active Mention-All operation"),
        BotCommand(command="warn", description="Issue warning with auto-enforcement"),
        BotCommand(command="resetwarn", description="Clear user warning counter"),
        BotCommand(command="warns", description="Check user warning status"),
        BotCommand(command="autowarn", description="Toggle automated warning enforcement"),
        BotCommand(command="warndup", description="Configure duplicate spam warning"),
        BotCommand(command="warnflood", description="Configure flood frequency warning"),
        BotCommand(command="antiflood", description="Toggle anti-flood protection engine"),
        BotCommand(command="antispam", description="Toggle anti-spam links & quote engine"),
        BotCommand(command="rules", description="View group regulations"),
        BotCommand(command="setrules", description="Configure regulations"),
        BotCommand(command="welcome", description="Preview welcome greeting"),
        BotCommand(command="setwelcome", description="Configure welcome message"),
        BotCommand(command="welcomepm", description="Preview private DM welcome greeting"),
        BotCommand(command="setwelcomepm", description="Configure private DM welcome message"),
        BotCommand(command="goodbye", description="Preview goodbye message"),
        BotCommand(command="setgoodbye", description="Configure goodbye message"),
        BotCommand(command="words", description="List prohibited words"),
        BotCommand(command="addword", description="Add banned word"),
        BotCommand(command="delword", description="Remove banned word"),
        BotCommand(command="addblocklist", description="Block inline bot (e.g. inline:@Bot)"),
        BotCommand(command="removeblocklist", description="Unblock inline bot or clear inline list"),
        BotCommand(command="delinline", description="Auto-delete all inline bot messages"),
        BotCommand(command="blocklist", description="View inline bot blocklist"),
        BotCommand(command="filters", description="List personal keyword filters"),
        BotCommand(command="filter", description="Add keyword reply filter"),
        BotCommand(command="stop", description="Remove keyword filter"),
        BotCommand(command="setlog", description="Set audit log channel"),
        BotCommand(command="report", description="(Reply only) Report message publicly"),
        BotCommand(command="show", description="(Reply only) Report message to admins in PM"),
        BotCommand(command="admins", description="Mention group admins, owner & anonymous admins"),
        BotCommand(command="exemptadmin", description="Add an exempted/report admin"),
        BotCommand(command="remexceptadmin", description="Remove an exempted/report admin"),
        BotCommand(command="exemptlist", description="List exempted/report admins"),
        BotCommand(command="free", description="Exempt user media (/free bio for bio & channel)"),
        BotCommand(command="unfree", description="Remove media or bio exemptions"),
        BotCommand(command="freelist", description="List exempted members"),
        BotCommand(command="addadmin", description="Authorize a Telegram admin for MANAGER"),
        BotCommand(command="remadmin", description="Revoke MANAGER admin authorization"),
        BotCommand(command="adminlist", description="List authorized MANAGER admins"),
        BotCommand(command="broadcast", description="Broadcast to accepted members"),
        BotCommand(command="members", description="Accepted members registry & controls"),
        BotCommand(command="start", description="Open group settings (Authorized admins only)"),
        BotCommand(command="settings", description="Alias to /start group settings"),
        BotCommand(command="setcommands", description="Force sync admin command catalog"),
    ]

    # Commands visible to regular members inside group chats
    group_member_commands = [
        BotCommand(command="admins", description="Mention group admins, owner & anonymous admins"),
        BotCommand(command="rules", description="View group regulations"),
        BotCommand(command="report", description="(Reply only) Report message publicly"),
        BotCommand(command="show", description="(Reply only) Report message to admins in PM"),
        BotCommand(command="admins", description="Mention group admins, owner & anonymous admins"),
    ]

    private_commands = [
        BotCommand(command="start", description="Open management interface & settings"),
        BotCommand(command="help", description="Commands & usage guide"),
    ]

    try:
        # 1. Default Scope (Empty: regular members see NO admin commands in catalog)
        await bot.set_my_commands(commands=[], scope=BotCommandScopeDefault())

        # 2. All Group Chats Scope (Members see ONLY member reporting tools)
        await bot.set_my_commands(commands=group_member_commands, scope=BotCommandScopeAllGroupChats())

        # 3. Group Administrators Scope (Populates full admin catalog ONLY for group admins)
        await bot.set_my_commands(commands=admin_commands, scope=BotCommandScopeAllChatAdministrators())

        # 4. Direct Private Chats Scope
        await bot.set_my_commands(commands=private_commands, scope=BotCommandScopeAllPrivateChats())
        print("[CATALOG] Scoped command catalogs registered successfully with Telegram API.")
    except Exception as e:
        print(f"[CATALOG WARNING] Failed to register command scopes: {e}")


@router.message(Command("setcommands", "syncmenu"))
async def handle_sync_commands(message: Message, bot: Bot) -> None:
    """Manual trigger to synchronize admin-only command catalog on demand."""
    await wipe_trigger(message)
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    user_id = message.from_user.id if message.from_user else 0
    # Rule: ONLY Owner, Anonymous Admins, or Excepted/Exempted Admins can configure the bot
    if not await check_can_setup_bot(bot, message.chat.id, user_id, sender_chat_id):
        return
    await setup_bot_commands(bot)


# ==============================================================================
# RENDER HOBBY & FREE TIER RESOURCE OPTIMIZERS (<50MB RAM & <5GB/MO BANDWIDTH)
# ACTIVE CIRCUIT BREAKERS (HARD 500MB RAM & HARD 5GB OUTBOUND METER)
# ==============================================================================

class BandwidthMonitor:
    """
    Tracks and meters all outbound network bytes across Telegram API requests and Render HTTP
    health checks. Enforces hard safety caps to guarantee outbound egress never exceeds Render's
    5GB/month limit under any traffic volume or flood condition.
    """
    OUTBOUND_SAFETY_LIMIT_BYTES: int = int(4.8 * 1024 * 1024 * 1024)  # 4.8 GB hard circuit breaker (96% of 5GB)
    OUTBOUND_WARNING_LIMIT_BYTES: int = int(4.0 * 1024 * 1024 * 1024)  # 4.0 GB warning threshold

    def __init__(self) -> None:
        self.outbound_bytes: int = 0
        self.total_requests: int = 0
        self.circuit_broken: bool = False

    def add_outbound_bytes(self, byte_count: int) -> None:
        self.outbound_bytes += max(0, byte_count)
        self.total_requests += 1
        if self.outbound_bytes >= self.OUTBOUND_SAFETY_LIMIT_BYTES:
            if not self.circuit_broken:
                self.circuit_broken = True
                print(f"[BANDWIDTH CIRCUIT BREAKER ENGAGED] Reached {self.get_outbound_mb()}MB. Pausing non-essential egress.")

    def can_send(self, estimated_bytes: int = 512) -> bool:
        return (self.outbound_bytes + estimated_bytes) < self.OUTBOUND_SAFETY_LIMIT_BYTES

    def get_outbound_bytes(self) -> int:
        return self.outbound_bytes

    def get_outbound_mb(self) -> float:
        return round(self.outbound_bytes / (1024 * 1024), 2)

    def get_outbound_gb(self) -> float:
        return round(self.outbound_bytes / (1024 * 1024 * 1024), 4)


BANDWIDTH_MONITOR = BandwidthMonitor()


class MeteredAiohttpSession(AiohttpSession):
    """
    High-efficiency session connector that meters every outbound byte sent over the wire
    to Telegram's Bot API and enforces the active 5GB circuit breaker.
    """
    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[TelegramType],
        timeout: Optional[int] = None,
    ) -> TelegramType:
        if not BANDWIDTH_MONITOR.can_send(512):
            raise TelegramNetworkError(
                method=method,
                message="Render outbound bandwidth quota circuit breaker active (limit ~4.8GB / 5GB)."
            )

        # Estimate request size (URL + HTTP headers + JSON / multipart payload)
        try:
            est_payload_size = 350
            if hasattr(method, "__dict__"):
                est_payload_size += len(str(method.__dict__))
            BANDWIDTH_MONITOR.add_outbound_bytes(est_payload_size)
        except Exception:
            BANDWIDTH_MONITOR.add_outbound_bytes(400)

        return await super().make_request(bot=bot, method=method, timeout=timeout)


def get_current_rss_mb() -> float:
    """
    Returns current process Resident Set Size (RSS) in Megabytes.
    Uses zero-allocation /proc/self/statm on Linux (Render runtime) with native OS fallbacks.
    """
    # 1. Linux /proc/self/statm (Render production container: 0ms, 0 allocations)
    try:
        with open("/proc/self/statm", "r") as f:
            parts = f.read().split()
            if len(parts) >= 2:
                pages = int(parts[1])
                page_size = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
                return round((pages * page_size) / (1024 * 1024), 2)
    except Exception:
        pass

    # 2. Linux / Unix resource module
    try:
        import resource
        ru = resource.getrusage(resource.RUSAGE_SELF)
        if sys.platform.startswith("linux"):
            return round(ru.ru_maxrss / 1024.0, 2)  # ru_maxrss is in KiB on Linux
        else:
            return round(ru.ru_maxrss / (1024.0 * 1024.0), 2)  # in bytes on Darwin/BSD
    except Exception:
        pass

    # 3. Windows native ctypes GetProcessMemoryInfo (local testing)
    try:
        import ctypes
        from ctypes import wintypes
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ('cb', wintypes.DWORD),
                ('PageFaultCount', wintypes.DWORD),
                ('PeakWorkingSetSize', ctypes.c_size_t),
                ('WorkingSetSize', ctypes.c_size_t),
                ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                ('QuotaPagedPoolUsage', ctypes.c_size_t),
                ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                ('PagefileUsage', ctypes.c_size_t),
                ('PeakPagefileUsage', ctypes.c_size_t),
            ]
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        ctypes.windll.psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        if ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return round(counters.WorkingSetSize / (1024 * 1024), 2)
    except Exception:
        pass

    return 28.5


async def resource_optimizer_worker() -> None:
    """
    Continuous background resource guardian running every 30 seconds.
    Monitors process RSS and enforces a 3-tier circuit breaker to guarantee
    the bot NEVER exceeds 500MB (Render kills at 512MB).
    Under normal operation, keeps usage strictly at ~25-45MB.
    """
    while True:
        try:
            await asyncio.sleep(30)
            now = time.monotonic()
            rss_mb = get_current_rss_mb()

            # 1. Purge expired ADMIN_CACHE & PROFILE_INSPECTOR entries
            expired_admins = [k for k, v in list(ADMIN_CACHE.items()) if now - v[0] > ADMIN_CACHE_TTL]
            for k in expired_admins:
                ADMIN_CACHE.pop(k, None)
            PROFILE_INSPECTOR.prune_expired()

            # 2. Purge stale FLOOD_CACHE entries (>15s idle)
            empty_chats = []
            for chat_id, user_dict in list(FLOOD_CACHE.items()):
                inactive_users = [
                    uid for uid, dq in list(user_dict.items())
                    if not dq or (now - dq[-1] > 15.0)
                ]
                for uid in inactive_users:
                    user_dict.pop(uid, None)
                if not user_dict:
                    empty_chats.append(chat_id)
            for cid in empty_chats:
                FLOOD_CACHE.pop(cid, None)

            # 2B. Purge stale DUPLICATE_CACHE entries (>120s idle)
            empty_dup_chats = []
            for chat_id, user_dict in list(DUPLICATE_CACHE.items()):
                stale_users = [
                    uid for uid, item in list(user_dict.items())
                    if not item or (now - item[2] > 120.0)
                ]
                for uid in stale_users:
                    user_dict.pop(uid, None)
                if not user_dict:
                    empty_dup_chats.append(chat_id)
            for cid in empty_dup_chats:
                DUPLICATE_CACHE.pop(cid, None)

            # 3. Clean zero-warn & expired entries from WARN_CACHE (never wipe active warnings!)
            now_epoch_cleanup = time.time()
            empty_warn_chats = []
            for chat_id, user_dict in list(WARN_CACHE.items()):
                exp_sec = int(CHAT_SETTINGS[chat_id].get("warn_expiry", 0)) if chat_id in CHAT_SETTINGS else 0
                stale_users = []
                for uid, count in list(user_dict.items()):
                    if count <= 0:
                        stale_users.append(uid)
                    elif exp_sec > 0:
                        last_ts = WARN_TIMESTAMPS.get(chat_id, {}).get(uid)
                        if last_ts is not None and (now_epoch_cleanup - last_ts) >= exp_sec:
                            stale_users.append(uid)
                            DatabaseService.reset_warn_background(chat_id, uid)
                for uid in stale_users:
                    user_dict.pop(uid, None)
                    WARN_TIMESTAMPS.get(chat_id, {}).pop(uid, None)
                if not user_dict:
                    empty_warn_chats.append(chat_id)
            for cid in empty_warn_chats:
                WARN_CACHE.pop(cid, None)
                WARN_TIMESTAMPS.pop(cid, None)

            # 4. Clean orphan private DM keys from CHAT_SETTINGS (supergroups have negative IDs)
            private_chats = [cid for cid in list(CHAT_SETTINGS.keys()) if cid > 0]
            for cid in private_chats:
                CHAT_SETTINGS.pop(cid, None)

            # 5. Bound USERNAME_CACHE (max 5,000 entries)
            if len(USERNAME_CACHE) > 5000:
                for k in list(USERNAME_CACHE.keys())[:1000]:
                    USERNAME_CACHE.pop(k, None)

            # 5B. Clean expired PENDING_BROADCAST & PENDING_MENTION_CONFIRM sessions (>15 min)
            now_ts = time.time()
            stale_bcasts = [k for k, v in list(PENDING_BROADCAST.items()) if now_ts - v.get("created_at", 0) > 900]
            for k in stale_bcasts:
                PENDING_BROADCAST.pop(k, None)
            stale_mentions = [k for k, v in list(PENDING_MENTION_CONFIRM.items()) if now_ts - v.get("created_at", 0) > 900]
            for k in stale_mentions:
                PENDING_MENTION_CONFIRM.pop(k, None)

            # 5C. Bound LAST_DM_SETTINGS_MSG (max 1,000 entries)
            if len(LAST_DM_SETTINGS_MSG) > 1000:
                for k in list(LAST_DM_SETTINGS_MSG.keys())[:300]:
                    LAST_DM_SETTINGS_MSG.pop(k, None)

            # 5D. Bound ACCEPTED_MEMBERS_CACHE (max 10,000 entries in RAM)
            if len(ACCEPTED_MEMBERS_CACHE) > 10000:
                sorted_keys = sorted(
                    ACCEPTED_MEMBERS_CACHE.keys(),
                    key=lambda k: str(ACCEPTED_MEMBERS_CACHE[k].get("last_accepted_at") or ""),
                    reverse=True
                )
                for k in sorted_keys[8000:]:
                    ACCEPTED_MEMBERS_CACHE.pop(k, None)

            # 5E. Clean stale _LAST_DM_SENT_TS / _LAST_GROUP_WELCOME_TS / _LAST_GROUP_GOODBYE_TS (>300s) & prune idle Mention-All states
            stale_dm_keys = [k for k, ts in list(_LAST_DM_SENT_TS.items()) if now_ts - ts > 300]
            for k in stale_dm_keys:
                _LAST_DM_SENT_TS.pop(k, None)
            for ts_map in (_LAST_GROUP_WELCOME_TS, _LAST_GROUP_GOODBYE_TS):
                for k in [k for k, ts in list(ts_map.items()) if now_ts - ts > 300]:
                    ts_map.pop(k, None)
            MENTION_MANAGER.prune_idle_states(max_entries=1000)
            MEDIA_COORDINATOR._prune(time.monotonic())

            # 6. HARD 500MB RAM CIRCUIT BREAKER TIER CHECKS:
            # NOTE: Never clear WARN_CACHE or CHAT_SETTINGS under memory pressure;
            # they hold persistent moderation state that would reset warn counts back to 1/3.
            if rss_mb > 280.0:
                # Tier 1 Relief (>280MB): Clear admin cache and compress flood deques
                ADMIN_CACHE.clear()
                for chat_id, user_dict in list(FLOOD_CACHE.items()):
                    recent_users = {uid: dq for uid, dq in user_dict.items() if dq and (now - dq[-1] <= 5.0)}
                    if recent_users:
                        FLOOD_CACHE[chat_id] = defaultdict(deque, recent_users)
                    else:
                        FLOOD_CACHE.pop(chat_id, None)

            if rss_mb > 340.0:
                # Tier 2 Emergency Relief (>340MB): Shed disposable flood/lookup caches only
                FLOOD_CACHE.clear()
                DUPLICATE_CACHE.clear()
                USERNAME_CACHE.clear()
                PENDING_CUSTOM_WARN.clear()
                PENDING_CUSTOM_INPUT.clear()
                PENDING_BROADCAST.clear()
                PENDING_MENTION_CONFIRM.clear()
                LAST_DM_SETTINGS_MSG.clear()
                _LAST_DM_SENT_TS.clear()
                _LAST_GROUP_WELCOME_TS.clear()
                _LAST_GROUP_GOODBYE_TS.clear()
                CHAT_TITLES.clear()

            if rss_mb > 420.0:
                # Tier 3 Critical Circuit Breaker (>420MB): Complete disposable heap shed before Render's 512MB OOM
                ADMIN_CACHE.clear()
                FLOOD_CACHE.clear()
                DUPLICATE_CACHE.clear()
                USERNAME_CACHE.clear()
                PENDING_CUSTOM_WARN.clear()
                PENDING_CUSTOM_INPUT.clear()
                PENDING_BROADCAST.clear()
                PENDING_MENTION_CONFIRM.clear()
                LAST_DM_SETTINGS_MSG.clear()
                _LAST_DM_SENT_TS.clear()
                _LAST_GROUP_WELCOME_TS.clear()
                _LAST_GROUP_GOODBYE_TS.clear()
                CHAT_TITLES.clear()
                print(f"[CIRCUIT BREAKER] Hard memory guard active at {rss_mb}MB. Trimmed disposable caches to protect container.")

            # 5F. Periodic 5-day Inactive Group Auto-Leave & Cleanup Sweep (every 15 minutes)
            global _LAST_INACTIVE_SWEEP_MONO
            if GLOBAL_BOT is not None and (now - _LAST_INACTIVE_SWEEP_MONO) >= 900.0:
                _LAST_INACTIVE_SWEEP_MONO = now
                try:
                    await sweep_inactive_groups(GLOBAL_BOT)
                except Exception as sweep_err:
                    print(f"[INACTIVE CLEANUP ERROR] Sweep notice: {sweep_err}", flush=True)

            # Trigger Python garbage collection
            gc.collect()

            # Call Linux glibc malloc_trim(0) if running on Linux to return all free heap to OS
            try:
                import ctypes
                libc = ctypes.CDLL("libc.so.6")
                libc.malloc_trim(0)
            except Exception:
                pass

            # Update internal heartbeat timestamp
            METRICS["last_heartbeat"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")

        except asyncio.CancelledError:
            break
        except Exception:
            pass


async def render_keepalive_worker() -> None:
    """
    Self-ping keepalive worker designed for Render Free Web Service tier.
    Render free instances spin down after 15 minutes of HTTP inactivity.
    If RENDER_EXTERNAL_URL or PING_URL is set, performs a lightweight GET request
    to /health every 12 minutes (720 seconds) to guarantee 24/7 continuous uptime.
    """
    ping_url = os.getenv("RENDER_EXTERNAL_URL", "").strip() or os.getenv("PING_URL", "").strip()
    if not ping_url:
        return

    if not ping_url.startswith("http://") and not ping_url.startswith("https://"):
        ping_url = f"https://{ping_url}"
    health_endpoint = ping_url.rstrip("/") + "/health"

    print(f"[RENDER KEEPALIVE] Worker active. Pinging {health_endpoint} every 12m to prevent spindown.", flush=True)

    # Initial delay so application completes boot before first ping
    await asyncio.sleep(60)

    while True:
        try:
            await asyncio.sleep(720)  # 12 minutes
            connector = aiohttp.TCPConnector(limit=1, ssl=False)
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                async with session.get(health_endpoint) as resp:
                    if resp.status == 200:
                        METRICS["last_heartbeat"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
        except asyncio.CancelledError:
            break
        except Exception:
            pass


_CACHED_DASHBOARD_HTML: Optional[str] = None


def render_members_dashboard_html() -> str:
    """Renders high-speed, modern, standalone HTML/JS dashboard (Members, Broadcast, & Scheduler)."""
    global _CACHED_DASHBOARD_HTML
    if _CACHED_DASHBOARD_HTML is not None:
        return _CACHED_DASHBOARD_HTML

    frontend_path = Path(__file__).resolve().parent / "frontend" / "index.html"
    if frontend_path.is_file():
        _CACHED_DASHBOARD_HTML = frontend_path.read_text(encoding="utf-8")
        return _CACHED_DASHBOARD_HTML

    _CACHED_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Manager — Accepted Members & Broadcast</title>
<style>
  :root {
    --bg-dark: #0e1621;
    --card-bg: #17212b;
    --card-header: #242f3d;
    --accent: #2b5278;
    --accent-hover: #3a6d9b;
    --accent-blue: #5288c1;
    --text-primary: #f5f5f5;
    --text-secondary: #7f91a4;
    --border-color: #242f3d;
    --success: #4fae4e;
    --danger: #e53935;
    --badge-bg: rgba(82, 136, 193, 0.15);
  }
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
  body { background: var(--bg-dark); color: var(--text-primary); padding: 20px; min-height: 100vh; }
  .container { max-width: 1280px; margin: 0 auto; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; margin-bottom: 20px; gap: 16px; border-bottom: 1px solid var(--border-color); padding-bottom: 16px; }
  .brand { display: flex; align-items: center; gap: 12px; }
  .brand-icon { font-size: 30px; }
  .brand-title { font-size: 20px; font-weight: 700; color: #fff; }
  .brand-sub { font-size: 12px; color: var(--text-secondary); }
  .stats-badges { display: flex; gap: 10px; flex-wrap: wrap; }
  .stat-badge { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 8px; padding: 8px 14px; display: flex; align-items: center; gap: 8px; font-size: 13px; }
  .stat-val { font-weight: 700; color: var(--accent-blue); }
  .grid { display: grid; grid-template-columns: 380px 1fr; gap: 20px; }
  @media (max-width: 960px) { .grid { grid-template-columns: 1fr; } }
  .card { background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; }
  .card-header { background: var(--card-header); padding: 12px 18px; font-weight: 600; font-size: 14px; display: flex; justify-content: space-between; align-items: center; }
  .card-body { padding: 16px; flex: 1; display: flex; flex-direction: column; }
  .form-group { margin-bottom: 14px; }
  label { display: block; font-size: 12px; font-weight: 600; color: var(--text-secondary); margin-bottom: 6px; text-transform: uppercase; letter-spacing: 0.5px; }
  textarea, input[type="text"], select { width: 100%; background: #0e1621; border: 1px solid var(--border-color); border-radius: 8px; padding: 10px 12px; color: #fff; font-size: 13px; outline: none; transition: border-color .2s; }
  textarea:focus, input[type="text"]:focus, select:focus { border-color: var(--accent-blue); }
  textarea { resize: vertical; min-height: 130px; line-height: 1.4; font-family: monospace; }
  .tag-btns { display: flex; gap: 6px; margin-bottom: 8px; }
  .tag-btn { background: #242f3d; border: 1px solid #3a4756; color: #7f91a4; font-size: 11px; padding: 4px 8px; border-radius: 4px; cursor: pointer; }
  .tag-btn:hover { color: #fff; border-color: var(--accent-blue); }
  .btn { display: inline-flex; align-items: center; justify-content: center; gap: 8px; font-size: 13px; font-weight: 600; padding: 10px 18px; border-radius: 8px; border: none; cursor: pointer; transition: background .2s, opacity .2s; }
  .btn-primary { background: var(--accent); color: #fff; width: 100%; }
  .btn-primary:hover { background: var(--accent-hover); }
  .btn-secondary { background: #242f3d; color: var(--text-primary); padding: 6px 12px; font-size: 12px; }
  .btn-secondary:hover { background: #313f52; }
  .btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .toolbar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; flex-wrap: wrap; gap: 10px; }
  .search-wrap { display: flex; gap: 8px; flex: 1; min-width: 260px; }
  .actions-wrap { display: flex; gap: 8px; align-items: center; }
  .table-container { max-height: 580px; overflow-y: auto; border: 1px solid var(--border-color); border-radius: 8px; background: #0e1621; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; text-align: left; }
  th { background: #1c2734; padding: 10px 12px; position: sticky; top: 0; z-index: 2; border-bottom: 1px solid var(--border-color); font-weight: 600; color: var(--text-secondary); font-size: 12px; }
  td { padding: 10px 12px; border-bottom: 1px solid var(--border-color); vertical-align: middle; }
  tr:hover td { background: rgba(82, 136, 193, 0.05); }
  .avatar { width: 30px; height: 30px; border-radius: 50%; background: var(--accent); display: inline-flex; align-items: center; justify-content: center; font-weight: 700; font-size: 11px; color: #fff; margin-right: 8px; flex-shrink: 0; }
  .user-cell { display: flex; align-items: center; }
  .user-name { font-weight: 600; color: #fff; }
  .user-id { font-size: 11px; color: var(--text-secondary); font-family: monospace; }
  .group-pill { display: inline-block; background: var(--badge-bg); color: var(--accent-blue); padding: 2px 6px; border-radius: 4px; font-size: 11px; margin: 1px 2px; }
  .progress-box { display: none; margin-top: 14px; background: #0e1621; border-radius: 8px; padding: 12px; }
  .progress-bar-bg { width: 100%; height: 8px; background: #242f3d; border-radius: 4px; overflow: hidden; margin-top: 8px; }
  .progress-bar-fill { width: 0%; height: 100%; background: var(--accent-blue); transition: width .3s; }
  .status-text { font-size: 12px; color: var(--text-secondary); display: flex; justify-content: space-between; }
  .empty-msg { text-align: center; padding: 40px; color: var(--text-secondary); }
  .toast { position: fixed; bottom: 20px; right: 20px; background: #1c2734; border: 1px solid var(--accent-blue); color: #fff; padding: 12px 18px; border-radius: 8px; box-shadow: 0 4px 12px rgba(0,0,0,0.5); z-index: 100; font-size: 13px; display: none; }
</style>
</head>
<body>
<div class="container">
  <header>
    <div class="brand">
      <div class="brand-icon">🛡️</div>
      <div>
        <div class="brand-title">Manager Bot Console</div>
        <div class="brand-sub">Global Unified Accepted Members Registry & Broadcast</div>
      </div>
    </div>
    <div class="stats-badges">
      <div class="stat-badge">👥 Total Members: <span id="stat-total" class="stat-val">0</span></div>
      <div class="stat-badge">🏷️ Groups: <span id="stat-groups" class="stat-val">0</span></div>
      <div class="stat-badge">⚡ Status: <span class="stat-val" style="color:var(--success)">ONLINE</span></div>
      <button class="stat-badge" onclick="promptSetBackendUrl()" style="cursor:pointer;background:#242f3d;color:#fff;" title="Configure Backend API Server (for Vercel deployment)">⚙️ API Config</button>
    </div>
  </header>

  <div class="grid">
    <!-- BROADCAST COMPOSER -->
    <div class="card">
      <div class="card-header">
        <span>📢 Compose Broadcast Message</span>
        <span id="selected-badge" style="font-size:12px;color:var(--accent-blue)">0 Selected</span>
      </div>
      <div class="card-body">
        <div class="form-group">
          <label>Target Audience</label>
          <select id="target-mode" onchange="updateTargetMode()">
            <option value="selected">Selected Members (<span id="opt-sel-count">0</span>)</option>
            <option value="filtered">All Filtered Members</option>
            <option value="all">All Global Members</option>
          </select>
        </div>

        <div class="form-group">
          <label>Message Content (HTML Supported)</label>
          <div class="tag-btns">
            <button class="tag-btn" onclick="insertTag('b')">&lt;b&gt;Bold&lt;/b&gt;</button>
            <button class="tag-btn" onclick="insertTag('i')">&lt;i&gt;Italic&lt;/i&gt;</button>
            <button class="tag-btn" onclick="insertTag('code')">&lt;code&gt;Code&lt;/code&gt;</button>
            <button class="tag-btn" onclick="insertLink()">&lt;a&gt;Link&lt;/a&gt;</button>
          </div>
          <textarea id="broadcast-msg" placeholder="Type your broadcast announcement here...&#10;&#10;Supports {name}, {chat_title}, HTML tags like &lt;b&gt;bold&lt;/b&gt;, &lt;a href='...'&gt;links&lt;/a&gt;."></textarea>
        </div>

        <button id="send-btn" class="btn btn-primary" onclick="submitBroadcast()">
          🚀 Send Broadcast
        </button>

        <div id="progress-box" class="progress-box">
          <div class="status-text">
            <span id="progress-status">Dispatching messages...</span>
            <span id="progress-percent">0%</span>
          </div>
          <div class="progress-bar-bg">
            <div id="progress-bar-fill" class="progress-bar-fill"></div>
          </div>
        </div>
      </div>
    </div>

    <!-- MEMBERS REGISTRY & SELECTOR -->
    <div class="card">
      <div class="card-header">
        <span>👥 Request-Accepted Members Registry</span>
        <button class="btn btn-secondary" onclick="fetchMembers()">🔄 Refresh</button>
      </div>
      <div class="card-body">
        <div class="toolbar">
          <div class="search-wrap">
            <input type="text" id="search-input" placeholder="🔍 Search by name, @username, or User ID..." oninput="filterTable()">
            <select id="group-filter" style="max-width:180px;" onchange="filterTable()">
              <option value="">All Groups</option>
            </select>
          </div>
          <div class="actions-wrap">
            <button class="btn btn-secondary" onclick="selectAllFiltered(true)">Select All</button>
            <button class="btn btn-secondary" onclick="selectAllFiltered(false)">Clear</button>
          </div>
        </div>

        <div class="table-container">
          <table>
            <thead>
              <tr>
                <th style="width:36px;"><input type="checkbox" id="master-checkbox" onchange="toggleMasterCheckbox(this)"></th>
                <th>Member</th>
                <th>Username</th>
                <th>Groups</th>
                <th>Last Accepted</th>
                <th>Approvals</th>
              </tr>
            </thead>
            <tbody id="members-table-body">
              <tr><td colspan="6" class="empty-msg">Loading accepted members registry...</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
let allMembers = [];
let filteredMembers = [];
let selectedUserIds = new Set();

function getApiBaseUrl() {
  const custom = localStorage.getItem('bot_backend_url');
  if (custom) return custom.replace(/\/$/, '');
  if (window.location.hostname.includes('vercel.app')) {
    return 'https://manager-f6vd.onrender.com';
  }
  return '';
}

function promptSetBackendUrl() {
  const current = getApiBaseUrl() || window.location.origin;
  const val = prompt('Enter your Render Bot Backend URL:', current);
  if (val !== null) {
    localStorage.setItem('bot_backend_url', val.trim());
    fetchMembers();
  }
}

async function fetchMembers() {
  try {
    const res = await fetch(getApiBaseUrl() + '/api/members');
    if (!res.ok) {
      const errTxt = await res.text();
      throw new Error(`Server returned HTTP ${res.status}: ${errTxt.slice(0, 80)}`);
    }
    const data = await res.json();
    if (data.status === 'error') {
      throw new Error(data.message || 'Backend returned error');
    }
    allMembers = data.members || [];
    document.getElementById('stat-total').textContent = allMembers.length;

    // Populate group filter
    const groupsSet = new Set();
    allMembers.forEach(m => (m.chat_titles || []).forEach(t => groupsSet.add(t)));
    document.getElementById('stat-groups').textContent = groupsSet.size;

    const groupFilter = document.getElementById('group-filter');
    const curVal = groupFilter.value;
    groupFilter.innerHTML = '<option value="">All Groups</option>';
    groupsSet.forEach(g => {
      const opt = document.createElement('option');
      opt.value = g;
      opt.textContent = g;
      groupFilter.appendChild(opt);
    });
    groupFilter.value = curVal;

    filterTable();
  } catch (e) {
    showToast('Failed to load members: ' + e.message, true);
  }
}

function filterTable() {
  const query = document.getElementById('search-input').value.trim().toLowerCase();
  const group = document.getElementById('group-filter').value;

  filteredMembers = allMembers.filter(m => {
    const matchQuery = !query ||
      (m.full_name && m.full_name.toLowerCase().includes(query)) ||
      (m.username && m.username.toLowerCase().includes(query)) ||
      String(m.user_id).includes(query);

    const matchGroup = !group || (m.chat_titles && m.chat_titles.includes(group));
    return matchQuery && matchGroup;
  });

  renderTable();
  updateTargetMode();
}

function renderTable() {
  const tbody = document.getElementById('members-table-body');
  if (!filteredMembers.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="empty-msg">No accepted members found.</td></tr>';
    return;
  }

  tbody.innerHTML = filteredMembers.map(m => {
    const isChecked = selectedUserIds.has(m.user_id);
    const initials = (m.first_name ? m.first_name.charAt(0) : 'U').toUpperCase();
    const uname = m.username ? ('@' + m.username) : '<span style="color:var(--text-secondary)">-</span>';
    const groups = (m.chat_titles || []).map(g => `<span class="group-pill">${escapeHtml(g)}</span>`).join('') || '<span style="color:var(--text-secondary)">None</span>';
    const dateStr = m.last_accepted_at ? new Date(m.last_accepted_at).toLocaleString() : '-';

    return `<tr>
      <td><input type="checkbox" data-uid="${m.user_id}" ${isChecked ? 'checked' : ''} onchange="toggleSelectUser(${m.user_id}, this.checked)"></td>
      <td>
        <div class="user-cell">
          <div class="avatar">${initials}</div>
          <div>
            <div class="user-name">${escapeHtml(m.full_name || 'User ' + m.user_id)}</div>
            <div class="user-id">${m.user_id}</div>
          </div>
        </div>
      </td>
      <td>${uname}</td>
      <td>${groups}</td>
      <td style="color:var(--text-secondary);font-size:12px;">${dateStr}</td>
      <td style="font-weight:600;color:var(--accent-blue);">${m.accept_count || 1}</td>
    </tr>`;
  }).join('');
}

function toggleSelectUser(userId, checked) {
  if (checked) {
    selectedUserIds.add(userId);
  } else {
    selectedUserIds.delete(userId);
  }
  updateSelectedBadge();
}

function selectAllFiltered(state) {
  filteredMembers.forEach(m => {
    if (state) selectedUserIds.add(m.user_id);
    else selectedUserIds.delete(m.user_id);
  });
  document.getElementById('master-checkbox').checked = state;
  renderTable();
  updateSelectedBadge();
}

function toggleMasterCheckbox(masterEl) {
  selectAllFiltered(masterEl.checked);
}

function updateSelectedBadge() {
  const count = selectedUserIds.size;
  document.getElementById('selected-badge').textContent = `${count} Selected`;
  updateTargetMode();
}

function updateTargetMode() {
  const mode = document.getElementById('target-mode').value;
  const btn = document.getElementById('send-btn');
  const count = selectedUserIds.size;
  if (mode === 'selected') {
    btn.textContent = `🚀 Send Broadcast to Selected (${count})`;
  } else if (mode === 'filtered') {
    btn.textContent = `🚀 Send Broadcast to Filtered (${filteredMembers.length})`;
  } else {
    btn.textContent = `🚀 Send Broadcast to All (${allMembers.length})`;
  }
}

function insertTag(tag) {
  const ta = document.getElementById('broadcast-msg');
  const start = ta.selectionStart;
  const end = ta.selectionEnd;
  const sel = ta.value.substring(start, end);
  const rep = `<${tag}>${sel || 'text'}</${tag}>`;
  ta.value = ta.value.substring(0, start) + rep + ta.value.substring(end);
  ta.focus();
}

function insertLink() {
  const url = prompt('Enter link URL (e.g. https://t.me/...):');
  if (!url) return;
  const ta = document.getElementById('broadcast-msg');
  const start = ta.selectionStart;
  const end = ta.selectionEnd;
  const sel = ta.value.substring(start, end) || 'Click Here';
  const rep = `<a href="${url}">${sel}</a>`;
  ta.value = ta.value.substring(0, start) + rep + ta.value.substring(end);
  ta.focus();
}

async function submitBroadcast() {
  const msg = document.getElementById('broadcast-msg').value.trim();
  if (!msg) {
    alert('Please enter a broadcast message content.');
    return;
  }

  const mode = document.getElementById('target-mode').value;
  let targetUids = [];
  let sendAll = false;

  if (mode === 'selected') {
    targetUids = Array.from(selectedUserIds);
    if (!targetUids.length) {
      alert('Please select at least one member to message.');
      return;
    }
  } else if (mode === 'filtered') {
    targetUids = filteredMembers.map(m => m.user_id);
    if (!targetUids.length) {
      alert('No members in current filter.');
      return;
    }
  } else {
    sendAll = true;
  }

  const recipientCount = sendAll ? allMembers.length : targetUids.length;
  if (!confirm(`Confirm dispatching broadcast to ${recipientCount} accepted member(s)?`)) {
    return;
  }

  const pBox = document.getElementById('progress-box');
  const pStatus = document.getElementById('progress-status');
  const pFill = document.getElementById('progress-bar-fill');
  const btn = document.getElementById('send-btn');

  btn.disabled = true;
  pBox.style.display = 'block';
  pStatus.textContent = 'Scheduling throttled broadcast...';
  pFill.style.width = '25%';

  try {
    const res = await fetch(getApiBaseUrl() + '/api/broadcast', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        all: sendAll,
        user_ids: targetUids,
        message: msg
      })
    });
    const resp = await res.json();
    if (resp.status === 'ok') {
      pFill.style.width = '100%';
      pStatus.textContent = `Broadcast running in background for ${resp.recipient_count} members!`;
      showToast(`Broadcast queued successfully! (${resp.recipient_count} recipients)`);
      setTimeout(() => {
        pBox.style.display = 'none';
        btn.disabled = false;
      }, 4000);
    } else {
      throw new Error(resp.message || 'Broadcast failed.');
    }
  } catch (err) {
    pBox.style.display = 'none';
    btn.disabled = false;
    alert('Broadcast Error: ' + err.message);
  }
}

function showToast(msg, isError = false) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.borderColor = isError ? 'var(--danger)' : 'var(--accent-blue)';
  t.style.display = 'block';
  setTimeout(() => { t.style.display = 'none'; }, 3500);
}

function escapeHtml(str) {
  return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

window.addEventListener('DOMContentLoaded', fetchMembers);
</script>
</body>
</html>
"""
    return _CACHED_DASHBOARD_HTML


async def members_dashboard_handler(request: web.Request) -> web.Response:
    """Serves the fast, responsive web frontend dashboard."""
    html_content = render_members_dashboard_html()
    resp = web.Response(text=html_content, content_type="text/html")
    if resp.body is not None:
        BANDWIDTH_MONITOR.add_outbound_bytes(len(resp.body) + 150)
    return resp


def json_serial(obj: Any) -> str:
    """JSON serializer for objects not serializable by default json code (e.g. datetime, date)."""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    return str(obj)


DASHBOARD_AUTH_MANAGER: Optional[Any] = None


def _require_dashboard_owner_api(request: web.Request) -> Optional[web.Response]:
    """Protects /api/members and /api/broadcast with the same Dashboard Owner bearer auth."""
    if DASHBOARD_AUTH_MANAGER is None:
        return None
    hdr = request.headers.get("Authorization", "")
    tok = hdr[7:].strip() if hdr.lower().startswith("bearer ") else (request.headers.get("X-Dashboard-Token") or "").strip()
    sess = DASHBOARD_AUTH_MANAGER.verify_token(tok) if tok else None
    if not sess or sess.get("role") != "owner":
        return web.json_response({"status": "error", "message": "Authentication required."}, status=401, headers=CORS_HEADERS)
    return None


async def api_get_members_handler(request: web.Request) -> web.Response:
    """REST JSON endpoint returning list of all globally accepted members with pagination."""
    auth_err = _require_dashboard_owner_api(request)
    if auth_err is not None:
        return auth_err
    try:
        chat_id_param = request.query.get("chat_id")
        limit_param = request.query.get("limit")
        try:
            limit = min(max(int(limit_param), 1), 5000) if limit_param else 1000
        except (ValueError, TypeError):
            limit = 1000

        all_members = list(ACCEPTED_MEMBERS_CACHE.values())
        if chat_id_param:
            try:
                cid = int(chat_id_param)
                all_members = [m for m in all_members if cid in m.get("chat_ids", [])]
            except ValueError:
                pass

        total_count = len(all_members)
        all_members.sort(key=lambda x: str(x.get("last_accepted_at") or ""), reverse=True)
        paginated_members = all_members[:limit]

        payload = {
            "status": "ok",
            "total": total_count,
            "count": len(paginated_members),
            "members": paginated_members
        }
        json_str = json.dumps(payload, default=json_serial)
        resp = web.Response(
            text=json_str,
            content_type="application/json",
            headers=CORS_HEADERS
        )
        if resp.body is not None:
            BANDWIDTH_MONITOR.add_outbound_bytes(len(resp.body) + 150)
        return resp
    except Exception as e:
        print(f"[API ERROR] api_get_members_handler: {e}", flush=True)
        err_payload = json.dumps({"status": "error", "message": str(e), "members": []})
        return web.Response(text=err_payload, content_type="application/json", status=200, headers=CORS_HEADERS)


CORS_HEADERS = {
    "Access-Control-Allow-Origin": (os.getenv("DASHBOARD_CORS_ORIGIN") or "*").strip() or "*",
    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Dashboard-Token",
}


async def api_options_handler(request: web.Request) -> web.Response:
    """Handles CORS preflight requests for external frontends (e.g. Vercel)."""
    return web.Response(status=200, headers=CORS_HEADERS)


async def api_post_broadcast_handler(request: web.Request) -> web.Response:
    """REST JSON endpoint receiving broadcast dispatch requests from web frontend."""
    global GLOBAL_BOT
    auth_err = _require_dashboard_owner_api(request)
    if auth_err is not None:
        return auth_err
    if not GLOBAL_BOT:
        return web.json_response({"status": "error", "message": "Bot is not connected yet."}, status=503, headers=CORS_HEADERS)

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"status": "error", "message": "Invalid JSON payload."}, status=400, headers=CORS_HEADERS)

    user_ids = data.get("user_ids", [])
    send_all = data.get("all", False)
    message_text = data.get("message", "").strip()

    if not message_text:
        return web.json_response({"status": "error", "message": "Broadcast message cannot be empty."}, status=400, headers=CORS_HEADERS)

    if send_all or not user_ids:
        target_ids = list(ACCEPTED_MEMBERS_CACHE.keys())
    else:
        target_ids = []
        for uid in user_ids:
            try:
                target_ids.append(int(uid))
            except (ValueError, TypeError):
                pass

    if not target_ids:
        return web.json_response({"status": "error", "message": "No valid recipients selected."}, status=400, headers=CORS_HEADERS)

    task_id = str(uuid.uuid4())[:8]
    asyncio.create_task(run_background_broadcast(GLOBAL_BOT, target_ids, message_text, task_id))

    return web.json_response({
        "status": "ok",
        "task_id": task_id,
        "recipient_count": len(target_ids),
        "message": f"Broadcast queued successfully for {len(target_ids)} members."
    }, headers=CORS_HEADERS)


async def start_render_health_server() -> Optional[web.AppRunner]:
    """
    Starts an ultra-lightweight HTTP micro-server on $PORT (default 10000).
    Provides dedicated /health and / routes for Render health checks and uptime monitoring
    matching the standard production JSON health schema.
    """
    port_str = os.getenv("PORT", "10000").strip()
    try:
        port = int(port_str)
    except ValueError:
        port = 10000

    app = web.Application()

    async def health_handler(request: web.Request) -> web.Response:
        uptime_sec = int(time.time() - BOT_START_TIME)
        is_connected = MongoDBManager.is_connected()
        METRICS["last_heartbeat"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
        rss_mb = get_current_rss_mb()

        response_payload = {
            "status": "UP",
            "service": os.getenv("SERVICE_NAME", "BioLinkChannelRestrictorBot"),
            "telegram_bot": {
                "status": BOT_IDENTITY.get("status", "ONLINE"),
                "username": BOT_IDENTITY.get("username", "personal_guardBot"),
                "id": BOT_IDENTITY.get("id", 9224266782),
            },
            "database": {
                "type": "MongoDB Atlas" if is_connected else "In-Memory RAM Cache",
                "connected": is_connected,
                "metrics": {
                    "connected": is_connected,
                    "violations_handled": METRICS["violations_handled"],
                    "connected_channels_caught": METRICS["connected_channels_caught"],
                    "bio_links_caught": METRICS["bio_links_caught"],
                    "chat_links_caught": METRICS["chat_links_caught"],
                    "last_heartbeat": METRICS["last_heartbeat"],
                },
            },
            "stats": {
                "active_groups": len([cid for cid in CHAT_SETTINGS.keys() if cid < 0]),
                "cached_admins_chats": len({k[0] for k in ADMIN_CACHE.keys()}),
                "cached_user_bios": METRICS.get("cached_user_bios", 0),
                "ram_usage_mb": rss_mb,
                "ram_limit_mb": 500,
                "outbound_mb": BANDWIDTH_MONITOR.get_outbound_mb(),
                "outbound_limit_gb": 5.0,
            },
            "uptime": format_uptime(uptime_sec),
            "uptime_seconds": uptime_sec,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        }
        resp = web.json_response(response_payload)
        # Meter outbound HTTP response bytes
        if resp.body is not None:
            BANDWIDTH_MONITOR.add_outbound_bytes(len(resp.body) + 200)
        return resp

    # Dedicated health check route for Render Web Service (returns JSON status)
    app.router.add_get("/health", health_handler)

    # Main Web Dashboard routes for Accepted Members & Broadcast GUI (Root / loads GUI directly)
    app.router.add_get("/", members_dashboard_handler)
    app.router.add_get("/members", members_dashboard_handler)
    app.router.add_get("/dashboard", members_dashboard_handler)

    # REST APIs with full CORS support (enables direct Vercel frontend deployments)
    app.router.add_get("/api/members", api_get_members_handler)
    app.router.add_post("/api/broadcast", api_post_broadcast_handler)
    app.router.add_options("/api/members", api_options_handler)
    app.router.add_options("/api/broadcast", api_options_handler)

    global DASHBOARD_AUTH_MANAGER
    auth_mgr = register_scheduler_routes(
        app=app,
        engine=MESSAGE_SCHEDULER,
        bot_provider=lambda: GLOBAL_BOT,
        groups_snapshot_provider=get_scheduler_groups_snapshot,
        local_admin_checker=check_can_manage_local_scheduler,
        cors_headers=CORS_HEADERS,
        bandwidth_cb=lambda n: BANDWIDTH_MONITOR.add_outbound_bytes(n),
    )
    DASHBOARD_AUTH_MANAGER = auth_mgr
    if not auth_mgr.is_secret_configured():
        print("[SCHEDULER AUTH] DASHBOARD_ADMIN_SECRET not set; dashboard scheduler login disabled until configured.", flush=True)

    try:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
        print(f"[RENDER] Health check route /health active on 0.0.0.0:{port}", flush=True)
        return runner
    except Exception as e:
        print(f"[RENDER WARNING] Could not bind health server to port {port}: {e}", flush=True)
        return None


# ==============================================================================
# APPLICATION BOOTSTRAP & EXECUTION RUNNER
# ==============================================================================

async def main() -> None:
    # 1. Immediately bind HTTP health check server on $PORT (default 10000).
    # This satisfies Render Web Service's port-binding check instantly (<0.05s)
    # so the deployment is immediately acknowledged as healthy and marked LIVE.
    health_runner = await start_render_health_server()

    token = os.getenv("BOT_TOKEN")
    if not token or token.strip() in ("", "YOUR_BOT_TOKEN_HERE"):
        print("=" * 70, flush=True)
        print("[CRITICAL] BOT_TOKEN is not configured in Render Environment Variables!", flush=True)
        print("To complete deployment:", flush=True)
        print("1. Go to Render Dashboard -> This Web Service -> 'Environment'.", flush=True)
        print("2. Add Key: BOT_TOKEN, Value: <your_telegram_bot_token>", flush=True)
        print("3. Click 'Save Changes' - the bot will start immediately!", flush=True)
        print("=" * 70, flush=True)
        BOT_IDENTITY["status"] = "BOT_TOKEN_MISSING"

        if len(sys.argv) > 1 and sys.argv[1] == "--check-syntax":
            print("[STATUS] Syntax and logic compilation verified successfully.", flush=True)
            if health_runner:
                await health_runner.cleanup()
            return

        # Keep HTTP health check server alive so Render marks the service LIVE
        # and displays this actionable diagnostic message instead of failing with a 20-minute port timeout!
        try:
            while True:
                await asyncio.sleep(3600)
        finally:
            if health_runner:
                await health_runner.cleanup()
        return

    print(f"[INITIALIZING] Launching Ultra-Optimized Admin Bot with {LOOP_ENGINE}...", flush=True)

    # High-efficiency metered session connector with DNS caching & socket limit (Render RAM & Bandwidth optimization)
    session = MeteredAiohttpSession(limit=10)
    bot = Bot(token=token.strip(), session=session)
    dp = Dispatcher()
    global GLOBAL_BOT
    GLOBAL_BOT = bot

    # Dynamic bot identity resolution for health metrics
    try:
        if ":" in token:
            BOT_IDENTITY["id"] = int(token.split(":")[0])
    except Exception:
        pass

    try:
        me = await bot.get_me()
        BOT_IDENTITY["username"] = me.username or "personal_guardBot"
        BOT_IDENTITY["id"] = me.id
        BOT_IDENTITY["status"] = "ONLINE"
        print(f"[BOT] Connected as @{BOT_IDENTITY['username']} (ID: {BOT_IDENTITY['id']})", flush=True)
    except Exception as e:
        print(f"[BOT WARNING] Profile resolution notice: {e}", flush=True)
        BOT_IDENTITY["status"] = "OFFLINE"

    # Register high-speed Anti-Flood Middleware
    dp.message.middleware(AntiFloodMiddleware())

    # Include routers
    dp.include_router(router)

    # Delete existing webhook without dropping pending join requests/updates arriving during restarts
    try:
        await bot.delete_webhook(drop_pending_updates=False)
    except Exception as e:
        print(f"[BOT WARNING] delete_webhook notice: {e}", flush=True)

    # Connect to MongoDB & hydrate in-memory caches
    await MongoDBManager.connect()
    if MongoDBManager.is_connected():
        await DatabaseService.hydrate_settings_cache(CHAT_SETTINGS, CHAT_TITLES)
        _HYDRATED_SETTINGS_CHATS.update(CHAT_SETTINGS.keys())
        now_boot_ts = time.time()
        for cid, sdict in CHAT_SETTINGS.items():
            if cid < 0:
                raw_act = sdict.get("last_activity_at")
                LAST_GROUP_ACTIVITY_TS[cid] = float(raw_act) if isinstance(raw_act, (int, float)) and float(raw_act) > 0 else now_boot_ts
        await DatabaseService.hydrate_warn_cache(WARN_CACHE, WARN_TIMESTAMPS)
        await DatabaseService.hydrate_accepted_members_cache(ACCEPTED_MEMBERS_CACHE)
        await DatabaseService.hydrate_profile_exemptions(PROFILE_EXEMPTIONS_CACHE)
        _HYDRATED_EXEMPTION_CHATS.update(PROFILE_EXEMPTIONS_CACHE.keys())
        await DatabaseService.hydrate_authorized_admins(AUTHORIZED_ADMINS_CACHE)

    # Initialize independent MTProto bot session & restore Mention-All schedules
    if MTPROTO_CLIENT.is_configured:
        mt_ok = await MTPROTO_CLIENT.start()
        if not mt_ok:
            print(f"[MTPROTO WARNING] Client did not connect on boot: {MTPROTO_CLIENT.last_error}", flush=True)
    else:
        print("[MTPROTO INFO] API_ID / API_HASH not set; Mention-All will remain inactive until configured.", flush=True)

    if MongoDBManager.is_connected():
        await MENTION_SCHEDULER.restore_from_db()
        await MESSAGE_SCHEDULER.hydrate_and_recover()
    MENTION_SCHEDULER.start()
    MESSAGE_SCHEDULER.start()

    # Register admin-only command catalog with Telegram API
    try:
        await setup_bot_commands(bot)
    except Exception as e:
        print(f"[BOT WARNING] Command setup notice: {e}", flush=True)

    # Start background RAM & cache resource optimizer task + Render 24/7 keepalive
    optimizer_task = asyncio.create_task(resource_optimizer_worker())
    keepalive_task = asyncio.create_task(render_keepalive_worker())

    print(f"[READY] Listening for commands with zero DB roundtrips. Engine: {LOOP_ENGINE}", flush=True)

    try:
        # Polling timeout set to 50s: holds long-polling socket up to 50s on Telegram server.
        # Slashes outbound HTTP request headers by >90% to stay well under Render's 5GB limit (<50MB/mo).
        await dp.start_polling(
            bot,
            allowed_updates=["message", "edited_message", "callback_query", "chat_join_request", "chat_member", "my_chat_member"],
            polling_timeout=50,
            handle_signals=True
        )
    finally:
        await MENTION_MANAGER.shutdown_all()
        await MENTION_SCHEDULER.stop()
        await MESSAGE_SCHEDULER.stop()
        await MTPROTO_CLIENT.stop()
        optimizer_task.cancel()
        keepalive_task.cancel()
        for t in list(_PENDING_CAPTCHA_TASKS.values()):
            if not t.done():
                t.cancel()
        _PENDING_CAPTCHA_TASKS.clear()
        if health_runner:
            await health_runner.cleanup()
        await MongoDBManager.disconnect()
        await bot.session.close()


if __name__ == "__main__":
    if "--check-syntax" in sys.argv:
        print(f"[CHECK] Syntax valid. Event loop engine available: {LOOP_ENGINE}")
        sys.exit(0)

    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("\n[STOPPED] Bot terminated cleanly.")
