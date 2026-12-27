"""
Authoritative 29-Category Catalog, Backward-Compatible Legacy Migration,
and Telegram Restriction Duration Semantics for the Advanced Media Block System.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

PUNISHMENT_ORDER: Tuple[str, ...] = ("off", "warn", "kick", "mute", "ban")

PUNISHMENT_RANK: Dict[str, int] = {
    "off": 0,
    "warn": 1,
    "mute": 2,
    "kick": 3,
    "ban": 4,
}

PUNISHMENT_ICONS: Dict[str, str] = {
    "off": "☑️",
    "warn": "❕",
    "kick": "❗",
    "mute": "🔇",
    "ban": "🚷",
}

PUNISHMENT_LABELS: Dict[str, str] = {
    "off": "☑️ Off",
    "warn": "❕ Warn",
    "kick": "❗ Kick",
    "mute": "🔇 Mute",
    "ban": "🚷 Ban",
}

MEDIA_TARGET_MODES: Tuple[str, ...] = ("members", "admins", "both")

MEDIA_TARGET_LABELS: Dict[str, str] = {
    "members": "👥 Members",
    "admins": "🛡️ Admins",
    "both": "🌐 Both",
}

DEFAULT_MUTE_DURATION_SEC = 900    # 15 minutes
DEFAULT_BAN_DURATION_SEC = 86400   # 1 day

MEDIA_MUTE_DURATION_PRESETS: Tuple[Tuple[int, str], ...] = (
    (30, "30s"),
    (60, "1m"),
    (300, "5m"),
    (600, "10m"),
    (1800, "30m"),
    (3600, "1h"),
    (21600, "6h"),
    (43200, "12h"),
    (86400, "1d"),
    (604800, "7d"),
    (0, "Permanent"),
)

MEDIA_BAN_DURATION_PRESETS: Tuple[Tuple[int, str], ...] = (
    (60, "1m"),
    (300, "5m"),
    (1800, "30m"),
    (3600, "1h"),
    (86400, "1d"),
    (604800, "7d"),
    (2592000, "30d"),
    (0, "Permanent"),
)

# Maps legacy 7 boolean flags on CHAT_SETTINGS <-> new category keys
LEGACY_FLAG_TO_CATEGORY: Dict[str, str] = {
    "block_sticker": "sticker",
    "block_animation": "gif",
    "block_document": "file",
    "block_audio": "audio",
    "block_voice": "voice",
    "block_photo": "photo",
    "block_video": "video",
}
CATEGORY_TO_LEGACY_FLAG: Dict[str, str] = {v: k for k, v in LEGACY_FLAG_TO_CATEGORY.items()}


@dataclass(frozen=True)
class MediaCategorySpec:
    key: str
    page: int
    icon: str
    label: str
    description: str
    api_supported: bool = True
    delete_supported: bool = True
    limitation_note: str = ""
    legacy_flag: Optional[str] = None


ALL_CATEGORIES: Tuple[MediaCategorySpec, ...] = (
    # ---------------- PAGE 1: Advanced & Potentially Risky Content (9) ----------------
    MediaCategorySpec(
        key="story",
        page=1,
        icon="📲",
        label="Story",
        description="Shared or forwarded Telegram Stories.",
        limitation_note="Matches official Message.story, reply_to_story, and story forwards.",
    ),
    MediaCategorySpec(
        key="widget",
        page=1,
        icon="🧩",
        label="Widget",
        description="Interactive Telegram WebApp / Login-Widget payloads.",
        limitation_note="Detects web_app_data, connected_website, and web_app/login_url inline buttons.",
    ),
    MediaCategorySpec(
        key="guest_bot",
        page=1,
        icon="🛸",
        label="Guest Bot",
        description="Messages originating through Telegram guest-bot callers.",
        limitation_note="Detects official guest_bot_caller_user, guest_bot_caller_chat, or guest_query_id.",
    ),
    MediaCategorySpec(
        key="inline_bot",
        page=1,
        icon="🤖",
        label="Inline Bot",
        description="Text or media generated via @inlinebot queries (via_bot).",
        limitation_note="Distinguishes via_bot inline results from ordinary group bots.",
    ),
    MediaCategorySpec(
        key="giveaway",
        page=1,
        icon="🎁",
        label="Giveaway",
        description="Telegram giveaway announcements, winners, and completion notices.",
        limitation_note="Telegram restricts deleting or punishing certain channel/system service notices.",
    ),
    MediaCategorySpec(
        key="contacts",
        page=1,
        icon="☎️",
        label="Contacts",
        description="Shared Telegram vCard contact cards (Message.contact).",
        limitation_note="Does not flag phone numbers written in ordinary text.",
    ),
    MediaCategorySpec(
        key="location",
        page=1,
        icon="📍",
        label="Location",
        description="Shared static locations, live locations, and venues.",
        limitation_note="Live-location coordinate updates do not trigger duplicate punishments.",
    ),
    MediaCategorySpec(
        key="payments",
        page=1,
        icon="💶",
        label="Payments",
        description="Invoices, Stars paid posts/media, and payment service events.",
        limitation_note="Payment service events may have Telegram deletion restrictions.",
    ),
    MediaCategorySpec(
        key="rich_msg",
        page=1,
        icon="🔣",
        label="Rich Message",
        description="Official Telegram RichMessage block structures.",
        limitation_note="Matches official Message.rich_message; normal bold/italic/URLs are excluded.",
    ),
    # ---------------- PAGE 2: Standard Media (10) ----------------
    MediaCategorySpec(
        key="photo",
        page=2,
        icon="📸",
        label="Photo",
        description="Standalone Telegram photo messages (with or without captions).",
        legacy_flag="block_photo",
    ),
    MediaCategorySpec(
        key="video",
        page=2,
        icon="🎞️",
        label="Video",
        description="Standard Telegram video files (excludes GIFs, round videos, and live photos).",
        legacy_flag="block_video",
    ),
    MediaCategorySpec(
        key="album",
        page=2,
        icon="🖼️",
        label="Album",
        description="Grouped multi-item media albums sharing media_group_id.",
        limitation_note="Punishes once per album and deletes all album items when Delete is ON.",
    ),
    MediaCategorySpec(
        key="live_photo",
        page=2,
        icon="✨",
        label="Live Photo",
        description="Official Telegram LivePhoto messages (Message.live_photo).",
    ),
    MediaCategorySpec(
        key="gif",
        page=2,
        icon="🎥",
        label="GIF",
        description="Animated GIF and MP4 animations (Message.animation).",
        legacy_flag="block_animation",
    ),
    MediaCategorySpec(
        key="sticker",
        page=2,
        icon="🃏",
        label="Sticker",
        description="Static WEBP stickers (excludes animated & video stickers).",
        legacy_flag="block_sticker",
    ),
    MediaCategorySpec(
        key="anim_stickers",
        page=2,
        icon="🎭",
        label="Animated Stickers",
        description="Lottie animated (.tgs) and WEBM video stickers.",
    ),
    MediaCategorySpec(
        key="file",
        page=2,
        icon="💾",
        label="File",
        description="General documents & uploaded files (excludes animations/audio/voice).",
        legacy_flag="block_document",
    ),
    MediaCategorySpec(
        key="voice",
        page=2,
        icon="🎤",
        label="Voice",
        description="Telegram voice notes (Message.voice).",
        legacy_flag="block_voice",
    ),
    MediaCategorySpec(
        key="audio",
        page=2,
        icon="🎧",
        label="Audio",
        description="Music & audio files (Message.audio).",
        legacy_flag="block_audio",
    ),
    # ---------------- PAGE 3: Special Content & Text Formatting (10) ----------------
    MediaCategorySpec(
        key="round_video",
        page=3,
        icon="👁️",
        label="Round Video",
        description="Circular Telegram video notes (Message.video_note).",
    ),
    MediaCategorySpec(
        key="anim_games",
        page=3,
        icon="🎲",
        label="Animated Games",
        description="Animated dice interactions (🎲🎯🏀⚽🎳🎰 via Message.dice).",
    ),
    MediaCategorySpec(
        key="anim_emoji",
        page=3,
        icon="😀",
        label="Animated Emoji",
        description="Standalone single Unicode emoji messages (e.g. 😂, ❤️, 🔥).",
        api_supported=True,
        delete_supported=True,
        limitation_note=(
            "Matches when a user sends exactly one standalone emoji with no extra text, "
            "spaces, numbers, symbols, or multiple emojis."
        ),
    ),
    MediaCategorySpec(
        key="prem_emoji",
        page=3,
        icon="👾",
        label="Premium Emoji",
        description="Custom emoji entities inside message text or media captions.",
        limitation_note="Detects official custom_emoji entities regardless of sender Premium status.",
    ),
    MediaCategorySpec(
        key="polls",
        page=3,
        icon="📊",
        label="Polls",
        description="Regular Telegram polls and quizzes (Message.poll).",
        limitation_note="Poll votes and edited state updates do not trigger repeat punishments.",
    ),
    MediaCategorySpec(
        key="checklist",
        page=3,
        icon="📋",
        label="Checklist",
        description="Interactive Telegram checklist messages (Message.checklist).",
        limitation_note="Task check/uncheck updates do not trigger repeat punishments.",
    ),
    MediaCategorySpec(
        key="uppercase",
        page=3,
        icon="🆎",
        label="Uppercase",
        description="Excessive uppercase ratio in Unicode letters (ignores short words & symbols).",
        limitation_note="Default threshold: >= 8 cased letters and >= 70% uppercase.",
    ),
    MediaCategorySpec(
        key="games",
        page=3,
        icon="🎮",
        label="Games",
        description="Bot HTML5 Game messages (Message.game).",
    ),
    MediaCategorySpec(
        key="spoiler",
        page=3,
        icon="💭",
        label="Spoiler",
        description="Hidden spoiler text spans inside message text or captions.",
    ),
    MediaCategorySpec(
        key="spoiler_media",
        page=3,
        icon="🌌",
        label="Spoiler Media",
        description="Photos, videos, or animations flagged with has_media_spoiler=True.",
    ),
)

CATEGORY_MAP: Dict[str, MediaCategorySpec] = {c.key: c for c in ALL_CATEGORIES}
PAGE_CATEGORIES: Dict[int, Tuple[MediaCategorySpec, ...]] = {
    1: tuple(c for c in ALL_CATEGORIES if c.page == 1),
    2: tuple(c for c in ALL_CATEGORIES if c.page == 2),
    3: tuple(c for c in ALL_CATEGORIES if c.page == 3),
}


def normalize_punishment(raw: Any) -> str:
    val = str(raw or "off").strip().lower()
    if val in PUNISHMENT_RANK:
        return val
    return "off"


def normalize_media_target(raw: Any) -> str:
    val = str(raw or "members").strip().lower()
    return val if val in MEDIA_TARGET_MODES else "members"


def should_apply_media_target(settings: Dict[str, Any], is_admin: bool) -> bool:
    """Returns True if Media Block applies to the sender role ('members', 'admins', or 'both')."""
    target = normalize_media_target(settings.get("media_target", "members"))
    if target == "both":
        return True
    if target == "admins":
        return bool(is_admin)
    return not bool(is_admin)


def migrate_legacy_media_settings(settings: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """
    Idempotently initializes settings['media_rules'] from legacy block_* booleans
    and media_action if missing, preserving existing configured rules untouched.
    """
    raw_rules = settings.get("media_rules")
    if isinstance(raw_rules, dict) and raw_rules:
        # Ensure all configured entries are valid dicts without activating unconfigured categories
        normalized: Dict[str, Dict[str, Any]] = {}
        for k, spec in CATEGORY_MAP.items():
            entry = raw_rules.get(k)
            if isinstance(entry, dict):
                pun = normalize_punishment(entry.get("punishment", "off"))
                d_en = bool(entry.get("delete", False)) and spec.delete_supported
                normalized[k] = {"punishment": pun, "delete": d_en}
            else:
                leg = spec.legacy_flag
                if leg and settings.get(leg):
                    pun = "warn" if settings.get("media_action") == "warn" else "off"
                    normalized[k] = {"punishment": pun, "delete": True}
                else:
                    normalized[k] = {"punishment": "off", "delete": False}
        settings["media_rules"] = normalized
        return normalized

    rules: Dict[str, Dict[str, Any]] = {}
    legacy_action = "warn" if settings.get("media_action") == "warn" else "off"
    for spec in ALL_CATEGORIES:
        if spec.legacy_flag and settings.get(spec.legacy_flag):
            rules[spec.key] = {"punishment": legacy_action, "delete": True}
        else:
            rules[spec.key] = {"punishment": "off", "delete": False}
    settings["media_rules"] = rules
    return rules


def get_normalized_media_rules(settings: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    rules = settings.get("media_rules")
    if not isinstance(rules, dict) or len(rules) < len(ALL_CATEGORIES):
        rules = migrate_legacy_media_settings(settings)
    else:
        # Sync any direct legacy boolean overrides (e.g. settings["block_sticker"] = True)
        legacy_action = "warn" if settings.get("media_action") == "warn" else "off"
        for lf, cat_key in LEGACY_FLAG_TO_CATEGORY.items():
            if settings.get(lf):
                cur = rules.get(cat_key)
                if not isinstance(cur, dict) or (cur.get("punishment", "off") == "off" and not cur.get("delete")):
                    rules[cat_key] = {"punishment": legacy_action, "delete": True}
    return rules


def get_category_rule(settings: Dict[str, Any], key: str) -> Dict[str, Any]:
    rules = get_normalized_media_rules(settings)
    spec = CATEGORY_MAP.get(key)
    entry = rules.get(key)
    if not isinstance(entry, dict):
        return {"punishment": "off", "delete": False}
    pun = normalize_punishment(entry.get("punishment", "off"))
    del_on = bool(entry.get("delete", False)) and (spec.delete_supported if spec else True)
    return {"punishment": pun, "delete": del_on}


def set_category_punishment(settings: Dict[str, Any], key: str, punishment: str) -> Dict[str, Any]:
    rules = get_normalized_media_rules(settings)
    pun = normalize_punishment(punishment)
    cur = get_category_rule(settings, key)
    rules[key] = {"punishment": pun, "delete": cur["delete"]}
    legacy_flag = CATEGORY_TO_LEGACY_FLAG.get(key)
    if legacy_flag:
        settings[legacy_flag] = (pun != "off") or cur["delete"]
    settings["_media_active_flag"] = any(
        r.get("punishment", "off") != "off" or bool(r.get("delete", False))
        for k, r in rules.items()
        if CATEGORY_MAP.get(k) and CATEGORY_MAP[k].api_supported
    )
    return rules[key]


def toggle_category_delete(settings: Dict[str, Any], key: str) -> Dict[str, Any]:
    spec = CATEGORY_MAP.get(key)
    rules = get_normalized_media_rules(settings)
    cur = get_category_rule(settings, key)
    new_del = False if (spec and not spec.delete_supported) else (not cur["delete"])
    rules[key] = {"punishment": cur["punishment"], "delete": new_del}
    legacy_flag = CATEGORY_TO_LEGACY_FLAG.get(key)
    if legacy_flag:
        settings[legacy_flag] = (cur["punishment"] != "off") or new_del
    settings["_media_active_flag"] = any(
        r.get("punishment", "off") != "off" or bool(r.get("delete", False))
        for k, r in rules.items()
        if CATEGORY_MAP.get(k) and CATEGORY_MAP[k].api_supported
    )
    return rules[key]


def has_any_active_media_rule(settings: Dict[str, Any]) -> bool:
    """
    O(1) fast-path check returning True if ANY supported category has punishment != 'off' or delete == True.
    Also respects direct legacy boolean mutations (e.g. settings['block_sticker'] = True).
    """
    for lf in LEGACY_FLAG_TO_CATEGORY:
        if settings.get(lf):
            return True
    cached = settings.get("_media_active_flag")
    if isinstance(cached, bool) and isinstance(settings.get("media_rules"), dict) and len(settings["media_rules"]) >= len(ALL_CATEGORIES):
        return cached
    rules = get_normalized_media_rules(settings)
    active = any(
        (r.get("punishment", "off") != "off" or bool(r.get("delete", False)))
        for k, r in rules.items()
        if CATEGORY_MAP.get(k) and CATEGORY_MAP[k].api_supported
    )
    settings["_media_active_flag"] = active
    return active


def compute_telegram_until_date(duration_sec: int, now_ts: Optional[float] = None) -> Optional[int]:
    """
    Safely maps duration_sec onto Telegram's until_date semantics:
    - 0 -> None (Permanent)
    - Timed restrictions < 30s are treated as PERMANENT by Telegram Bot API!
      We add a safety floor (>= 35s from now) so 30s temporary mutes never accidentally become permanent.
    - Timed restrictions > 365d are capped at 365d (31536000s) so they don't exceed 366d and turn permanent.
    """
    sec = int(duration_sec or 0)
    if sec <= 0:
        return None
    safe_sec = max(35, min(31536000, sec))
    base = float(now_ts) if now_ts is not None else time.time()
    return int(base + safe_sec)
