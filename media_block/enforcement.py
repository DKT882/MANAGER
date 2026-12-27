"""
Centralized Media Block Moderation Decision, Overlapping Rule Resolver,
Bounded Album Aggregation, Edit Deduplication, and Punishment Executor.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import ChatPermissions, Message

from .catalog import (
    CATEGORY_MAP,
    DEFAULT_BAN_DURATION_SEC,
    DEFAULT_MUTE_DURATION_SEC,
    PUNISHMENT_RANK,
    compute_telegram_until_date,
    get_normalized_media_rules,
    has_any_active_media_rule,
    should_apply_media_target,
)
from .detector import classify_message_categories

logger = logging.getLogger("Manager.MediaBlock")


class AlbumModerationCoordinator:
    """
    Bounded in-memory coordinator for:
    1) Single-punishment & full-deletion across multi-message media_group_id albums.
    2) Deduplicating edited_message live-location / poll / checklist updates.
    Zero per-album background tasks; automatic capacity/TTL eviction.
    """

    def __init__(self, album_ttl: float = 20.0, msg_ttl: float = 60.0) -> None:
        self._album_ttl = album_ttl
        self._msg_ttl = msg_ttl
        # (chat_id, media_group_id) -> {"punished": bool, "ts": float}
        self._albums: Dict[Tuple[int, str], Dict[str, Any]] = {}
        # (chat_id, message_id) -> float monotonic timestamp
        self._seen_msgs: Dict[Tuple[int, int], float] = {}

    def clear(self) -> None:
        self._albums.clear()
        self._seen_msgs.clear()

    def _prune(self, now: float) -> None:
        if len(self._albums) > 1500:
            for k in [k for k, v in list(self._albums.items()) if (now - v["ts"]) > self._album_ttl]:
                self._albums.pop(k, None)
            if len(self._albums) > 1500:
                for k in list(self._albums.keys())[:400]:
                    self._albums.pop(k, None)
        if len(self._seen_msgs) > 4000:
            for k in [k for k, ts in list(self._seen_msgs.items()) if (now - ts) > self._msg_ttl]:
                self._seen_msgs.pop(k, None)
            if len(self._seen_msgs) > 4000:
                for k in list(self._seen_msgs.keys())[:1000]:
                    self._seen_msgs.pop(k, None)

    def was_message_moderated(self, chat_id: int, message_id: int) -> bool:
        now = time.monotonic()
        ts = self._seen_msgs.get((int(chat_id), int(message_id)))
        return ts is not None and (now - ts) < self._msg_ttl

    def mark_message_moderated(self, chat_id: int, message_id: int) -> None:
        now = time.monotonic()
        self._prune(now)
        self._seen_msgs[(int(chat_id), int(message_id))] = now

    def claim_album_punishment(self, chat_id: int, media_group_id: str) -> bool:
        """
        Atomically claims the single allowed punishment slot for a media_group_id BEFORE any await.
        Prevents concurrent coroutine races during async delete/API calls.
        """
        now = time.monotonic()
        self._prune(now)
        key = (int(chat_id), str(media_group_id))
        rec = self._albums.get(key)
        if rec and (now - rec["ts"]) <= self._album_ttl:
            if rec.get("punished", False):
                return False
            rec["punished"] = True
            return True
        self._albums[key] = {"punished": True, "ts": now}
        return True

    def should_issue_album_punishment(self, chat_id: int, media_group_id: str) -> bool:
        """Atomic alias preserved for compatibility."""
        return self.claim_album_punishment(chat_id, media_group_id)

    def mark_album_punished(self, chat_id: int, media_group_id: str) -> None:
        now = time.monotonic()
        key = (int(chat_id), str(media_group_id))
        rec = self._albums.setdefault(key, {"punished": True, "ts": now})
        rec["punished"] = True
        rec["ts"] = now


def resolve_overlapping_rules(
    matched_categories: List[str],
    rules: Dict[str, Dict[str, Any]],
) -> Tuple[bool, str, List[str]]:
    """
    Resolves overlapping category policies using priority Ban > Kick > Mute > Warn > Off.
    Returns (should_delete, chosen_punishment, triggered_category_keys).
    """
    should_delete = False
    best_pun = "off"
    best_rank = 0
    triggered: List[str] = []

    for key in matched_categories:
        spec = CATEGORY_MAP.get(key)
        if not spec or not spec.api_supported:
            continue
        r = rules.get(key)
        if not isinstance(r, dict):
            continue
        pun = str(r.get("punishment", "off")).lower()
        d_en = bool(r.get("delete", False)) and spec.delete_supported
        if pun == "off" and not d_en:
            continue
        triggered.append(key)
        if d_en:
            should_delete = True
        rank = PUNISHMENT_RANK.get(pun, 0)
        if rank > best_rank:
            best_rank = rank
            best_pun = pun

    return should_delete, best_pun, triggered


async def evaluate_and_enforce_media_block(
    message: Message,
    bot: Bot,
    settings: Dict[str, Any],
    is_admin: bool,
    is_exempt_media: bool,
    coordinator: AlbumModerationCoordinator,
    warn_fn: Callable[[Bot, int, Any, int, str], Awaitable[Any]],
    audit_fn: Callable[[int, int, int, str, str], Any],
    metrics_dict: Dict[str, Any],
    format_duration_fn: Callable[[int], str],
    is_edited: bool = False,
) -> bool:
    """
    Unified Media Block execution pipeline.
    Returns True if a moderation action (delete and/or punishment) took effect.
    """
    if not should_apply_media_target(settings, is_admin) or not has_any_active_media_rule(settings):
        return False

    chat_id = int(message.chat.id)
    msg_id = int(message.message_id)
    user = getattr(message, "from_user", None)
    bot_id = getattr(bot, "id", None) or 0

    # Never punish the Manager Bot itself
    if user and bot_id and int(user.id) == int(bot_id):
        return False

    # Never double-punish edited live locations, polls, or already-moderated message IDs
    if is_edited and coordinator.was_message_moderated(chat_id, msg_id):
        return False
    if not is_edited and coordinator.was_message_moderated(chat_id, msg_id):
        return False

    # Respect /free media exemption (except non-exempt text categories like uppercase/spoiler? Keep consistent: /free media exempts standard/rich media)
    if is_exempt_media:
        return False

    matched = classify_message_categories(message, settings=settings)
    if not matched:
        return False

    # Edited updates for live location ticks / poll state ticks / checklist ticks should not re-trigger unless edited caption adds new violation
    if is_edited:
        filtered = [c for c in matched if c not in ("location", "polls", "checklist")]
        if not filtered:
            return False
        matched = filtered

    rules = get_normalized_media_rules(settings)
    should_delete, chosen_pun, triggered = resolve_overlapping_rules(matched, rules)
    if not triggered:
        return False

    coordinator.mark_message_moderated(chat_id, msg_id)

    # Determine whether sender identity is safely actionable (never punish anonymous/channel placeholders as normal users)
    uid = int(user.id) if user else 0
    unpunishable_sender = (
        user is None
        or getattr(message, "sender_chat", None) is not None
        or uid in (1087968824, 777000, 0)
    )

    # Atomically claim the single album punishment BEFORE any await (delete/API)
    mg_id = getattr(message, "media_group_id", None)
    issue_punishment = (chosen_pun != "off") and (not unpunishable_sender)
    if issue_punishment and mg_id:
        if not coordinator.claim_album_punishment(chat_id, str(mg_id)):
            issue_punishment = False

    acted = False

    # 1. Delete message at most once (if enabled)
    if should_delete:
        for attempt in range(2):
            try:
                await message.delete()
                acted = True
                break
            except TelegramRetryAfter as rf:
                await asyncio.sleep(min(float(getattr(rf, "retry_after", 1) or 1), 5.0))
            except (TelegramBadRequest, TelegramForbiddenError):
                break
            except Exception:
                break

    # 2. Execute at most one strongest punishment
    reason_labels = ", ".join(CATEGORY_MAP[k].label for k in triggered if k in CATEGORY_MAP)
    reason = f"Media Block ({reason_labels})"

    if issue_punishment and not unpunishable_sender:
        if mg_id:
            coordinator.mark_album_punished(chat_id, str(mg_id))
        try:
            if chosen_pun == "warn":
                await warn_fn(bot, chat_id, user, bot_id, reason)
                acted = True
            elif chosen_pun == "kick":
                await bot.ban_chat_member(chat_id=chat_id, user_id=uid)
                await bot.unban_chat_member(chat_id=chat_id, user_id=uid)
                acted = True
                audit_fn(chat_id, bot_id, uid, "kick", reason)
            elif chosen_pun == "mute":
                dur_sec = int(settings.get("media_mute_duration", settings.get("flood_duration", DEFAULT_MUTE_DURATION_SEC)))
                until_dt = compute_telegram_until_date(dur_sec)
                await bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=uid,
                    permissions=ChatPermissions(
                        can_send_messages=False,
                        can_send_media_messages=False,
                        can_send_other_messages=False,
                        can_add_web_page_previews=False,
                    ),
                    until_date=until_dt,
                )
                acted = True
                audit_fn(chat_id, bot_id, uid, "mute", f"{reason} [{format_duration_fn(dur_sec)}]")
            elif chosen_pun == "ban":
                dur_sec = int(settings.get("media_ban_duration", settings.get("warn_duration", DEFAULT_BAN_DURATION_SEC)))
                until_dt = compute_telegram_until_date(dur_sec)
                await bot.ban_chat_member(chat_id=chat_id, user_id=uid, until_date=until_dt)
                acted = True
                audit_fn(chat_id, bot_id, uid, "ban", f"{reason} [{format_duration_fn(dur_sec)}]")
        except TelegramRetryAfter as rf:
            logger.warning("Media Block RetryAfter %ss in chat %s", getattr(rf, "retry_after", "?"), chat_id)
        except (TelegramForbiddenError, TelegramBadRequest) as e:
            logger.warning("Media Block punishment rejected in chat %s for user %s: %s", chat_id, uid, e)
        except Exception as e:
            logger.warning("Media Block punishment failed in chat %s: %s", chat_id, e)

    if acted:
        metrics_dict["violations_handled"] = int(metrics_dict.get("violations_handled", 0)) + 1

    return acted
